from __future__ import annotations

import json
import re
from typing import Callable, NamedTuple

from lib import dashboard_accounts, heal
from lib.dashboard_pages.common import _chip, _e, _num, _panel, _span, duration
from lib.health import CODE_COMPONENTS, COMPONENTS, DASHBOARD, DASHBOARD_PUSH, OWNING_BOTS, WAITER
from lib.dashboard_static import read_asset

QUEUED = "Queued. Applies within about 2 minutes."
READ_ONLY = "read-only: sign-in is not available here"
WAITING = "waiting for the poller's next cycle"
NO_CHANGES = "no changes yet"
LOCAL_FILE = "machines.local.yml"
_COMP_TONE = {"up": "ok", "stale": "warn", "down": "bad"}

CSS = read_asset("css/machine.css")
SCRIPT = read_asset("js/machine.js").replace("__MC_MACHINE__", json.dumps({
    "queued": QUEUED,
    "readOnly": READ_ONLY,
    "waiting": WAITING,
    "noChanges": NO_CHANGES,
    "localFile": LOCAL_FILE,
    "services": {component: service for component in COMPONENTS
                 if component != WAITER and (service := heal.service_of(component, "")) is not None},
    "bots": sorted(OWNING_BOTS),
}, separators=(",", ":")).replace("<", "\\u003c"))


class Lever(NamedTuple):
    field: str
    value: object
    locked: str | None


class Fault(NamedTuple):
    kind: str
    title: str
    facts: tuple[tuple[str, str], ...]
    chips: tuple[str, ...]
    count: int
    device: str | None = None
    disable: Lever | None = None
    handoff: dict | None = None


class Needs(NamedTuple):
    known: bool
    error: str | None
    faults: tuple[Fault, ...]


class Card(NamedTuple):
    name: str
    role: str
    reach: str
    reach_tone: str
    held: str
    enabled: bool
    drain: bool
    drain_chip: tuple[str, str] | None
    slot_max: int | None
    comps: tuple[tuple[str, str], ...]
    note: str
    levers: tuple[Lever, ...]
    restart: tuple[tuple[str, str], ...]
    away: str | None
    action: dict | None


class Pipe(NamedTuple):
    key: str
    chip: tuple[str, str] | None
    parts: tuple[tuple[str, str | None], ...]


class Log(NamedTuple):
    present: bool
    flagged: tuple[tuple[str, str], ...]
    lines: tuple[tuple[str, str | None], ...]


class Devices(NamedTuple):
    cards: tuple[Card, ...]
    total_slots: int
    total_comps: int
    machines_yml: str


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _lock(device: dict, field: str) -> str | None:
    return f"{field} is set in {LOCAL_FILE}" if field in (device.get("local_overrides") or ()) else None


_LOG_KINDS = (
    (re.compile(r"exit rc=(?!0\b)\d+"), "bad"),
    (re.compile(r"Traceback"), "bad"),
    (re.compile(r"\b\w*(?:Error|Exception):"), "bad"),
    (re.compile(r"\b(?:ERROR|CRITICAL)\b"), "bad"),
    (re.compile(r"\b(?:WARNING|WARN)\b"), "warn"),
    (re.compile(r"another orch poll owns"), "warn"),
    (re.compile(r"poller start"), "start"),
)


def _log_kinds(lines: list[str]) -> list[str | None]:
    kinds: list[str | None] = []
    traceback = False
    for line in lines:
        if traceback and line[:1].isspace():
            kinds.append("bad")
            continue
        traceback = "Traceback" in line
        kinds.append(next((kind for pattern, kind in _LOG_KINDS if pattern.search(line)), None))
    return kinds


_ANCHOR = re.compile(r"[A-Za-z0-9_-]+")


def _matrix_key(row: dict) -> str:
    return f"{row['component']} · {row['bot']}" if row.get("bot") else row["component"]


def _valid_anchor(value: object) -> str | None:
    return value if isinstance(value, str) and _ANCHOR.fullmatch(value) else None


_BROKEN_STATES = (("down", "bad"), ("stale", "warn"))


def _no_waiter_text(row: dict) -> str:
    return (
        f"no waiter for {row['harness']}: {row['count']} queued job"
        + ("" if row["count"] == 1 else "s")
        + f" ({', '.join(row['jobs'])})"
    )


def broken_items(health: dict) -> list[dict]:
    rows = [row for row in health.get("components") or [] if row.get("configured") is not False]
    items = []
    for state, tone in _BROKEN_STATES:
        for row in rows:
            if row["state"] != state:
                continue
            age = row.get("last_seen_age_seconds")
            anchor = _valid_anchor(row.get("anchor"))
            items.append({
                "kind": state, "what": _matrix_key(row), "device": row["device"], "tone": tone,
                "for_seconds": age, "last_seen_et": row.get("last_seen_et"),
                "reason": row.get("reason") or ("never seen" if age is None else ""),
                "anchor": f"broken-{anchor}" if anchor else None,
            })
    for row in health.get("no_waiter") or []:
        anchor = _valid_anchor(row.get("anchor"))
        items.append({
            "kind": "no-waiter", "what": f"queued job · {row['harness']}", "device": None,
            "tone": "bad", "for_seconds": None, "last_seen_et": None, "reason": _no_waiter_text(row),
            "anchor": f"broken-{anchor}" if anchor else None,
        })
    return items


def _out_of_reach(snapshot: dict) -> list[dict]:
    devices = (snapshot.get("slots") or {}).get("devices") or []
    return [device for device in devices
            if (probe := device.get("probe")) and probe["answered"] is False and probe["tried_at"] is not None]


def _unreachable(snapshot: dict, items: list[dict]) -> tuple[Fault, ...]:
    now = snapshot["generated_at_epoch"]
    intervals = {row["device"]: row.get("interval_seconds")
                 for row in (snapshot.get("health") or {}).get("components") or []
                 if row["component"] == "device-probe"}
    faults = []
    for device in _out_of_reach(snapshot):
        name, probe, slot_max = device["name"], device["probe"], device.get("slot_max")
        down = sum(item["kind"] == "down" and item["device"] == name and item["what"] != "device-probe"
                   for item in items)
        chips = ((f"{_plural(down, 'component')} down",) if down else ()) + (
            (f"{_plural(slot_max, 'slot')} out of the pool",)
            if device.get("enabled") and isinstance(slot_max, int) and not isinstance(slot_max, bool) else ())
        interval = intervals.get(name)
        answered_at = probe.get("answered_at")
        facts = (
            (f"Last try {duration(probe.get('tried_age_seconds'))} ago",
             "interval unknown" if interval is None else f"tried every {duration(interval)}"),
            ("Answered", probe.get("error") or "no answer recorded"),
            ("Last answered", "never" if answered_at is None else f"{duration(now - answered_at)} ago"),
        )
        disable = Lever("enabled", True, _lock(device, "enabled")) if device.get("enabled") else None
        faults.append(Fault("unreachable", f"{name} cannot be reached", facts, chips, 1,
                            device=name, disable=disable))
    return tuple(faults)


def _down(snapshot: dict, items: list[dict]) -> tuple[Fault, ...]:
    away = {device["name"] for device in _out_of_reach(snapshot)}
    facts = tuple((f"{item['what']} on {item['device']}", item["reason"])
                  for item in items if item["kind"] == "down" and item["device"] not in away)
    return (Fault("down", f"{_plural(len(facts), 'component')} down", facts, (), len(facts)),) if facts else ()


def _heal_text(heal: dict | None, now: float) -> str:
    if not heal:
        return "unknown"
    if heal["decision"] == "unknown":
        return f"unknown: {heal['reason']}"
    until = heal.get("until")
    return heal["reason"] + (f", next try in {duration(until - now)}"
                             if isinstance(until, (int, float)) and until > now else "")


def _old_code(snapshot: dict, items: list[dict]) -> tuple[Fault, ...]:
    health = snapshot.get("health") or {}
    away = {device["name"] for device in _out_of_reach(snapshot)}
    rows = [row for row in health.get("components") or []
            if row.get("stale_code") and row.get("configured") is not False
            and row["state"] != "down" and row["device"] not in away]
    if not rows:
        return ()
    now = snapshot["generated_at_epoch"]
    facts = (("Checkout", health["code_version"]),) + tuple(
        (f"{_matrix_key(row)} on {row['device']} runs {row['version']}", _heal_text(row.get("heal"), now))
        for row in rows)
    return (Fault("old-code", f"{_plural(len(rows), 'component')} on old code", facts, (), len(rows)),)


def version_drift(health: dict | None) -> dict:
    """newest: the checkout's version; behind: configured code components on
    another known version (lib/health.py stale_code); unknown: configured code
    components whose version is unknown, not counted as behind."""
    health = health or {}
    rows = [
        row for row in health.get("components") or []
        if row.get("configured") is not False and row.get("component") in CODE_COMPONENTS
    ]
    return {
        "newest": str(health.get("code_version") or "unknown"),
        "behind": [row["label"] for row in rows if row.get("stale_code")],
        "unknown": [row["label"] for row in rows if row.get("version") == "unknown"],
    }


def _ci_pool(snapshot: dict, items: list[dict]) -> tuple[Fault, ...]:
    failing = [read for read in (snapshot.get("ci_pool") or {}).get("reads") or [] if read["ok"] is False]
    if not failing:
        return ()
    queued = (snapshot.get("ci_lane") or {}).get("queued") or 0
    facts = tuple((read["repo"], f"{read['error'] or 'no error recorded'}, {duration(read['age_seconds'])} ago")
                  for read in failing)
    chips = (f"{_plural(queued, 'PR')} waiting on a runner",) if queued > 0 else ()
    return (Fault("ci-pool", f"CI runner pool: {_plural(len(failing), 'read')} failing", facts, chips,
                  len(failing)),)


FAULTS: dict[str, Callable[[dict, list[dict]], tuple[Fault, ...]]] = {
    "unreachable": _unreachable, "down": _down, "old-code": _old_code, "ci-pool": _ci_pool,
}

SUB_NAV = (
    ("Health and devices", "machine.html"),
    ("Accounts", "accounts.html"),
    ("Routing", "accounts.html#routing"),
    ("Rules", "accounts.html#rules"),
)


def needs_model(snapshot: dict) -> Needs:
    health = snapshot.get("health") or {}
    items = broken_items(health)
    faults = tuple(fault for build in FAULTS.values() for fault in build(snapshot, items))
    published = {(row["kind"], row["device"]): row for row in snapshot.get("machine_faults") or []}
    return Needs(bool(health.get("known")), health.get("error") or None, tuple(
        fault._replace(handoff=published.get((fault.kind, fault.device))) for fault in faults
    ))


def _reach(probe: dict | None) -> tuple[str, str]:
    if not probe:
        return "not probed", "muted"
    if probe.get("answered") is True:
        return "reachable", "ok"
    if probe.get("answered") is False and probe.get("tried_at") is not None:
        return "out of reach", "bad"
    return "not probed", "muted"


def _value(value: object) -> str:
    if value is None:
        return "—"
    return json.dumps(value) if isinstance(value, bool) else str(value)


_ACTIONS = ("restart", "update-code", "bootstrap")


def _latest(snapshot: dict, name: str, targets: tuple[str | None, ...]) -> dict | None:
    rows = (snapshot.get("settings") or {}).get("results") or []
    return next((row for row in reversed(rows) if row.get("device") == name and row.get("target") in targets), None)


def _device_result(snapshot: dict, name: str) -> dict | None:
    return _latest(snapshot, name, (None,))


def _device_action(snapshot: dict, name: str) -> dict | None:
    return _latest(snapshot, name, _ACTIONS)


def _row_text(row: dict) -> tuple[str, str]:
    result, error, restart = row.get("result"), row.get("error"), row.get("target") == "restart"
    ran = ["restarted " + ", ".join(row["restarted"])] if restart and row.get("restarted") else []
    pending = row.get("pending") or []
    if row.get("waiting"):
        notes = [WAITING]
    elif pending:
        notes = ["; ".join(pending) if restart else "restart pending: " + ", ".join(pending)]
    else:
        notes = []
    why = [str(error)] if error else []
    if result == "applied":
        moved = [f"at {row['new']}"] if row.get("target") == "update-code" and row.get("new") else []
        boot = [str(row["new"])] if row.get("target") == "bootstrap" and row.get("new") else []
        return "ok", " · ".join(["applied", *ran, *moved, *boot, *why])
    if result in ("pending", "refused", "failed"):
        details = [*ran, *notes, *why]
        tone = "warn" if result == "pending" else "bad"
        return tone, f"{result}: " + " · ".join(details) if details else result
    if result == "superseded":
        return "muted", f"superseded by {row['superseded_by']}" if row.get("superseded_by") else "superseded"
    return "muted", f"{result}: {error}" if error else str(result or "")


def _result_suffix(row: dict) -> str | None:
    if row.get("result") == "superseded":
        return f"superseded by {row['superseded_by']}" if row.get("superseded_by") else None
    if row.get("result") != "pending":
        return None
    if row.get("waiting"):
        return WAITING
    pending = row.get("pending") or []
    return "restart pending: " + ", ".join(pending) if pending else None


def _result_summary(row: dict | None) -> str:
    if row is None:
        return NO_CHANGES
    field = row.get("field") or "—"
    parts = [f"last change {row['result']}: {field} {_value(row.get('previous'))} → {_value(row.get('new'))}"]
    when = row.get("applied_at") or row.get("requested_at")
    if when:
        parts.append(str(when))
    if row.get("error"):
        parts.append(str(row["error"]))
    suffix = _result_suffix(row)
    if suffix:
        parts.append(suffix)
    return " · ".join(parts)


def _levers(device: dict) -> tuple[Lever, ...]:
    return (
        Lever("slot_max", device.get("slot_max"), _lock(device, "slot_max")),
        Lever("drain", bool(device.get("drain")), _lock(device, "drain")),
        Lever("enabled", bool(device.get("enabled")), _lock(device, "enabled")),
    )


def _restart_options(rows: list[dict]) -> tuple[tuple[str, str], ...]:
    services = dict.fromkeys(service for row in rows
                             if (service := heal.service_of(row["component"], row["bot"])) is not None)
    waiters = (("waiters", "all waiters"),) if any(service.startswith("waiter:") for service in services) else ()
    return waiters + tuple((service, service.replace(":", " · ")) for service in services)


def devices_model(snapshot: dict) -> Devices:
    slots = snapshot.get("slots") or {}
    health = snapshot.get("health") or {}
    known = bool(health.get("known"))
    comp_rows = [row for row in (health.get("components") or []) if row.get("configured") is not False] if known else []
    cards = []
    for device in slots.get("devices") or []:
        name = device["name"]
        role = "local · orch host" if device.get("local") else "remote"
        reach, reach_tone = _reach(device.get("probe"))
        slot_max = device.get("slot_max")
        held_n = device.get("held") or 0
        held = f"{held_n} of {'—' if slot_max is None else slot_max} slots held"
        enabled = bool(device.get("enabled"))
        drain = bool(device.get("drain"))
        drain_chip = (("draining", "warn") if held_n else ("drained", "ok")) if drain else None
        rows = [row for row in comp_rows if row["device"] == name]
        comps = tuple((_matrix_key(row), _COMP_TONE.get(row["state"], "muted")) for row in rows)
        up = sum(tone == "ok" for _, tone in comps)
        comp_summary = f"{up} of {len(comps)} up" if comps else ("no components" if known else "health unknown")
        note = f"{comp_summary} · {_result_summary(_device_result(snapshot, name))}"
        cards.append(Card(name, role, reach, reach_tone, held, enabled, drain, drain_chip,
                          slot_max, comps, note, _levers(device), _restart_options(rows),
                          f"Not possible while {name} is out of reach." if reach == "out of reach" else None,
                          _device_action(snapshot, name)))
    total_slots = sum(c.slot_max for c in cards if isinstance(c.slot_max, int) and not isinstance(c.slot_max, bool))
    total_comps = sum(len(c.comps) for c in cards)
    return Devices(tuple(cards), total_slots, total_comps, slots.get("machines_yml") or "absent")


def _fault(fault: Fault) -> str:
    facts = "".join(f"<li>{_span('mc-m-what', what)}{_span('mc-m-why', why)}</li>" for what, why in fault.facts)
    chips = f'<p class="mc-m-chips">{"".join(_chip(text, "bad") for text in fault.chips)}</p>' if fault.chips else ""
    act = ""
    if fault.disable is not None and fault.device is not None:
        locked = fault.disable.locked
        lock = f'<span class="mc-m-lock" data-locked="enabled">{_e(locked)}</span>' if locked else ""
        act = (
            '<p class="mc-m-act">'
            f'<button class="mc-m-btn mc-m-warn" type="button" data-device="{_e(fault.device)}" '
            f'data-field="enabled" disabled="">Take {_e(fault.device)} out of the pool</button>'
            f'{lock}<span class="mc-m-out" role="status"></span></p>'
        )
    if fault.handoff is not None:
        handed_at = fault.handoff.get("handed_at")
        handoff = (
            _span("mc-m-out muted", f"Driver has it since {handed_at}") if handed_at else
            f'<button class="mc-m-btn" type="button" data-field="fault" data-fault="{_e(fault.kind)}" '
            f'data-device="{_e(fault.device or "")}" disabled="">Hand it to the driver</button>'
        )
        act += f'<p class="mc-m-act">{handoff}<span class="mc-m-out" role="status"></span></p>'
    return f'<div class="mc-m-fault"><h3>{_e(fault.title)}</h3>{chips}<ul class="mc-m-facts">{facts}</ul>{act}</div>'


def _unknown_health(needs: Needs) -> str:
    line = f"Health is unknown: {_e(needs.error)}." if needs.error else "Health is unknown."
    return f'<p class="empty">{line}</p>'


def needs_fixing(needs: Needs) -> str:
    if not needs.faults:
        body = _unknown_health(needs) if not needs.known else '<p class="empty">Nothing needs fixing.</p>'
        return _panel("mc-fix", "Needs fixing", body)
    count = sum(fault.count for fault in needs.faults)
    body = "".join(map(_fault, needs.faults))
    if not needs.known:
        body += _unknown_health(needs)
    return _panel("mc-fix", "Needs fixing", body, count=count, count_cls="count bad")


def _card(card: Card) -> str:
    head = (
        f'<div class="mc-m-card-head"><h3>{_e(card.name)}</h3>'
        f'{_chip(card.role, "muted")}{_chip(card.reach, card.reach_tone)}'
        f'{_chip("disabled", "warn") if not card.enabled else ""}'
        f'{_chip(card.drain_chip[0], card.drain_chip[1]) if card.drain_chip else ""}'
        f'<span class="mc-m-held">{_e(card.held)}</span></div>'
    )
    comps = (
        '<div class="mc-m-comps">'
        + "".join(
            f'<span class="mc-m-comp {tone}"><span class="mc-m-sq" aria-hidden="true"></span>{_e(label)}</span>'
            for label, tone in card.comps
        )
        + "</div>"
        if card.comps else ""
    )
    slot_val = "" if card.slot_max is None else str(card.slot_max)
    levers = (
        '<div class="mc-m-levers">'
        f'<label class="mc-m-slots">slots<input class="mc-m-in" type="number" min="1" max="64" '
        f'data-field="slot_max" aria-label="slot_max for {_e(card.name)}" value="{_e(slot_val)}" disabled=""></label>'
        '<button class="mc-m-btn" type="button" data-field="apply" disabled="">Apply</button>'
        f'<button class="mc-m-btn" type="button" data-field="drain" '
        f'aria-pressed="{"true" if card.drain else "false"}" disabled="">'
        f'{"Stop draining" if card.drain else "Drain"}</button>'
        f'<button class="mc-m-btn" type="button" data-field="enabled" '
        f'aria-pressed="{"true" if card.enabled else "false"}" disabled="">'
        f'{"Disable" if card.enabled else "Enable"}</button>'
        '</div>'
    )
    options = "".join(f'<option value="{_e(value)}">{_e(label)}</option>'
                      for value, label in (("", "a component…"), *card.restart))
    levers += (
        '<div class="mc-m-levers">'
        f'<label class="mc-m-slots">restart<select class="mc-m-in mc-m-pick" data-field="component" '
        f'aria-label="component to restart on {_e(card.name)}" disabled="">{options}</select></label>'
        '<button class="mc-m-btn" type="button" data-field="restart" disabled="">Restart</button>'
        '<button class="mc-m-btn" type="button" data-field="update-code" disabled="">Update code</button>'
        '<button class="mc-m-btn" type="button" data-field="bootstrap" disabled="">Bootstrap / Repair</button>'
        '</div>'
    )
    locked = [(lever.field, lever.locked) for lever in card.levers if lever.locked]
    if card.away:
        locked.append(("restart", card.away))
    locks = (
        '<div class="mc-m-locks">'
        + "".join(f'<p class="mc-m-lock" data-locked="{_e(field)}">{_e(text)}</p>' for field, text in locked)
        + "</div>"
        if locked else ""
    )
    tone, text = _row_text(card.action) if card.action else ("", "")
    out_cls = f"mc-m-out {tone}" if tone else "mc-m-out"
    cls = "mc-m-card bad" if card.reach == "out of reach" else "mc-m-card"
    return (
        f'<article class="{cls}" data-device="{_e(card.name)}">'
        f'{head}{comps}<p class="mc-m-card-note">{_e(card.note)}</p>'
        f'<div class="mc-m-ctl">{levers}{locks}<div class="{out_cls}" role="status">{_e(text)}</div></div>'
        "</article>"
    )


def devices_panel(devices: Devices) -> str:
    count = (
        f"{_plural(len(devices.cards), 'device')} · {_plural(devices.total_slots, 'slot')} · "
        f"{_plural(devices.total_comps, 'component')}"
        if devices.cards else "0 devices"
    )
    inner = f'<p class="mc-m-note">{_e(READ_ONLY)}</p>'
    if devices.cards:
        inner += '<div class="mc-m-cards">' + "".join(_card(card) for card in devices.cards) + "</div>"
    else:
        inner += f'<p class="empty">no devices: machines.yml {_e(devices.machines_yml)}</p>'
    return _panel("mc-devices", "Devices", inner, count=count)


_POLL_TONE = {"ok": "ok", "late": "warn", "stale": "bad"}
_BUDGET_TONE = {"ok": "ok", "deferring": "warn", "exhausted": "bad", "rate_limited": "bad"}
_POLL_STATE = {"ok": ("OK", "ok"), "late": ("LATE", "warn"), "stale": ("STALE", "bad"),
               "unknown": ("UNKNOWN", "muted")}
_BUDGET_STATE = {"ok": ("OK", "ok"), "deferring": ("DEFERRING", "warn"),
                 "exhausted": ("EXHAUSTED", "bad"), "rate_limited": ("RATE LIMITED", "bad")}
_STATE_RANK = {"down": 0, "stale": 1, "unknown": 2, "up": 3}


def _poll(snapshot: dict) -> Pipe:
    health = snapshot["poller"].get("health") or {"state": "unknown"}
    state = health["state"]
    cycle = health.get("last_cycle_age_seconds")
    text = "cycle time unknown (live push off)" if cycle is None else f"last cycle {duration(cycle)} ago"
    return Pipe("poll", (state, _POLL_TONE.get(state, "muted")), ((text, None),))


def _poll_errors(snapshot: dict) -> Pipe:
    errors = snapshot["poller"]["errors"]
    hour, day = errors["last_hour"], errors["last_day"]
    parts = [(_num(hour), "bad" if hour else "ok"), (" in the last hour · ", None), (_num(day), "num"),
             (" in 24 h", None)]
    if errors["recent"]:
        latest = errors["recent"][0]
        parts.append((f" · latest: {latest['error']} {duration(latest['age_seconds'])} ago", None))
    return Pipe("poll errors", None, tuple(parts))


def _budget(snapshot: dict) -> Pipe:
    budget = snapshot["poller"].get("linear_budget")
    if not budget:
        return Pipe("Linear budget", ("unknown", "muted"), (("no Linear budget read", None),))
    state = budget["state"]
    deferrals = budget.get("deferrals_last_hour") or 0
    hits = (budget.get("exhausted_last_hour") or 0) + (budget.get("rate_limited_last_hour") or 0)
    return Pipe("Linear budget", (state.replace("_", " "), _BUDGET_TONE.get(state, "muted")), (
        (_num(deferrals), "warn" if deferrals else "ok"),
        (f" deferrals in the last hour · {_num(hits)} limit hits · {_num(budget.get('requests_per_hour'))} req/h, "
         f"{_num(budget.get('complexity_per_hour'))} complexity/h", None),
    ))


def _webhook(snapshot: dict) -> Pipe:
    hook = snapshot["poller"].get("linear_webhook")
    if not hook:
        return Pipe("Linear webhook", ("off", "muted"), (("no listener has run here", None),))
    age = hook.get("last_received_age_seconds")
    received = "never received" if age is None else f"last received {duration(age)} ago"
    if hook.get("last_event"):
        received += f" ({hook['last_event']})"
    if hook.get("warning"):
        chip, tail = ("missed", "bad"), hook["warning"]
    else:
        chip = ("quiet", "muted") if hook.get("note") else ("ok", "ok")
        tail = "nothing missed by the last reconcile"
    return Pipe("Linear webhook", chip, ((f"{received} · {tail}", None),))


def _feeder(snapshot: dict) -> Pipe:
    feeder = snapshot.get("feeder")
    if not feeder:
        return Pipe("feeder", ("none", "muted"), (("no feeder has run here", None),))
    failed = sum(item.get("state") == "error" for item in feeder.get("items") or [])
    text = (f"{_num(feeder.get('fed'))} fed · {_num(feeder.get('eligible'))} labelled ready · "
            f"{_num(feeder.get('waiting_capacity'))} waiting for a slot · "
            f"{_num(feeder.get('waiting_blocked'))} blocked")
    if failed:
        text += f" · {_num(failed)} failed"
    hook = snapshot["poller"].get("linear_webhook")
    if hook:
        text += f" · dirty queue {_num(hook.get('dirty'))}"
    return Pipe("feeder", ("error", "bad") if failed else ("ok", "ok"), ((text, None),))


def _dashboard(snapshot: dict) -> Pipe:
    health = snapshot.get("health") or {}
    rows = [row for row in health.get("components") or []
            if row["component"] in (DASHBOARD, DASHBOARD_PUSH) and row.get("configured") is not False]
    log = snapshot["poller"]["log"]
    written = (f"the log was written {duration(log['age_seconds'])} before this snapshot" if log["present"]
               else "poller.log is absent")
    if health.get("known") and rows:
        worst = min((row["state"] for row in rows), key=lambda state: _STATE_RANK.get(state, 2))
        chip = (worst, _COMP_TONE.get(worst, "muted"))
        if all(row["state"] == "up" for row in rows):
            names = " and ".join(row["component"] for row in rows)
            status = f"{names} {'is' if len(rows) == 1 else 'are'} up"
        else:
            status = ", ".join(f"{row['component']} {row['state']}" for row in rows)
    else:
        chip, status = ("unknown", "muted"), "no dashboard component reported"
    parts = [(f"{status} · {written}", None)]
    script = health.get("dashboard_http_script") or {}
    if script.get("status") == "different" and script.get("warning"):
        parts.append((f" · {script['warning']}", "warn"))
    return Pipe("dashboard", chip, tuple(parts))


PLUMBING = (_poll, _poll_errors, _budget, _webhook, _feeder, _dashboard)


def plumbing_model(snapshot: dict) -> tuple[Pipe, ...]:
    return tuple(build(snapshot) for build in PLUMBING)


def log_model(snapshot: dict) -> Log:
    log = snapshot["poller"]["log"]
    tail = log["tail"]
    lines = tuple(reversed(list(zip(tail, _log_kinds(tail)))))
    flagged = tuple((line, kind) for line, kind in lines if kind in ("bad", "warn"))
    return Log(bool(log["present"]), flagged, lines)


def _pipe(pipe: Pipe) -> str:
    chip = _chip(*pipe.chip) if pipe.chip else ""
    parts = "".join(_e(text) if tone is None else f'<b class="{tone}">{_e(text)}</b>' for text, tone in pipe.parts)
    return f'<div class="mc-m-kv">{_span("mc-m-k", pipe.key)}{chip}<span class="mc-m-v">{parts}</span></div>'


def plumbing_panel(pipes: tuple[Pipe, ...]) -> str:
    return _panel("mc-plumb", "Plumbing", "".join(map(_pipe, pipes)), count="how tickets get in and out")


def _log_lines(lines) -> str:
    return '<div class="mc-m-log">' + "".join(
        f'<div class="{kind}">{_e(line)}</div>' if kind else f"<div>{_e(line)}</div>" for line, kind in lines
    ) + "</div>"


def log_panel(log: Log) -> str:
    if not log.present:
        inner = '<p class="empty">poller.log is absent</p>'
    elif not log.lines:
        inner = '<p class="empty">poller.log is empty</p>'
    else:
        inner = (_log_lines(log.flagged) if log.flagged
                 else f'<p class="empty">no errors or warnings in the last {_plural(len(log.lines), "line")}</p>')
        inner += (f'<details class="mc-m-all"><summary>Show all {_plural(len(log.lines), "line")}</summary>'
                  f"{_log_lines(log.lines)}</details>")
    return _panel("mc-log", "poller.log", inner, count="newest first, redacted · errors and warnings only")


def how_note(snapshot: dict) -> str:
    host = ((snapshot.get("slots") or {}).get("box") or {}).get("name") or "the orch host"
    return (
        '<p class="mc-m-how"><b>How a fix gets there.</b> '
        f"A button sends a request to the dashboard on {_e(host)}. {_e(host)} carries it out on the device over "
        "the tailnet, the path Disable, Drain and account sign-in already use, and the row shows queued, then the "
        "result. So it works from a phone. A settings change applies within about 2 minutes; a sign-in starts "
        f"within seconds. It cannot work when {_e(host)} is down or the device is out of reach.</p>"
    )


def attention_badge(ident: str, count: int) -> str:
    hidden = "" if count else " hidden"
    say = ", 1 account/device pair needs attention" if count == 1 else f", {count} account/device pairs need attention"
    return (f'<span class="vh" id="{ident}-say">{say if count else ""}</span>'
            f'<span class="mc-n" id="{ident}-n"{hidden} aria-hidden="true">{count}</span>')


def head(current: str, account_count: int, tag: str | None = None) -> str:
    mark = ' aria-current="page"'
    badge = attention_badge("mc-accounts", account_count)
    links = "".join(f'<a href="{_e(href)}"{mark if href == current else ""}>{_e(label)}'
                    f'{badge if href == "accounts.html" else ""}</a>' for label, href in SUB_NAV)
    tag = f'<span class="mc-m-tag">{_e(tag)}</span>' if tag else ""
    return (f'<div class="mc-m-head"><h1 class="mc-m-title">Machine</h1><nav class="mc-m-sub" aria-label="Machine">'
            f"{links}</nav>{tag}</div>")


def main(snapshot: dict) -> str:
    account_count = dashboard_accounts.attention_count(snapshot.get("accounts") or [])
    return (
        head("machine.html", account_count, "What is wrong, and a way to fix it from here.")
        + needs_fixing(needs_model(snapshot))
        + how_note(snapshot)
        + devices_panel(devices_model(snapshot))
        + '<div class="mc-m-pair">'
        + plumbing_panel(plumbing_model(snapshot))
        + log_panel(log_model(snapshot))
        + "</div>"
    )
