"""The Machine page (#2458): its frame and the Needs fixing panel."""

from __future__ import annotations

from typing import Callable, NamedTuple

from lib.dashboard_pages.common import _chip, _e, _panel, _span, duration
from lib.dashboard_pages.system import _matrix_key, broken_items
from lib.dashboard_static import read_asset

CSS = read_asset("css/machine.css")
SCRIPT = read_asset("js/machine.js")


class Fault(NamedTuple):
    kind: str
    title: str
    facts: tuple[tuple[str, str], ...]
    chips: tuple[str, ...]
    count: int


class Needs(NamedTuple):
    known: bool
    error: str | None
    faults: tuple[Fault, ...]


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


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
            if device.get("enabled") and isinstance(slot_max, int) else ())
        interval = intervals.get(name)
        answered_at = probe.get("answered_at")
        facts = (
            (f"Last try {duration(probe.get('tried_age_seconds'))} ago",
             "interval unknown" if interval is None else f"tried every {duration(interval)}"),
            ("Answered", probe.get("error") or "no answer recorded"),
            ("Last answered", "never" if answered_at is None else f"{duration(now - answered_at)} ago"),
        )
        faults.append(Fault("unreachable", f"{name} cannot be reached", facts, chips, 1))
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
    return Needs(bool(health.get("known")), health.get("error") or None, faults)


def _fault(fault: Fault) -> str:
    facts = "".join(f"<li>{_span('mc-m-what', what)}{_span('mc-m-why', why)}</li>" for what, why in fault.facts)
    chips = f'<p class="mc-m-chips">{"".join(_chip(text, "bad") for text in fault.chips)}</p>' if fault.chips else ""
    return f'<div class="mc-m-fault"><h3>{_e(fault.title)}</h3>{chips}<ul class="mc-m-facts">{facts}</ul></div>'


def needs_fixing(needs: Needs) -> str:
    if not needs.known:
        line = f"Health is unknown: {_e(needs.error)}." if needs.error else "Health is unknown."
        return _panel("mc-fix", "Needs fixing", f'<p class="empty">{line}</p>')
    if not needs.faults:
        return _panel("mc-fix", "Needs fixing", '<p class="empty">Nothing needs fixing.</p>')
    count = sum(fault.count for fault in needs.faults)
    return _panel("mc-fix", "Needs fixing", "".join(map(_fault, needs.faults)), count=count, count_cls="count bad")


def main(snapshot: dict) -> str:
    current = ' aria-current="page"'
    links = "".join(f'<a href="{_e(href)}"{current if href == "machine.html" else ""}>{_e(label)}</a>'
                    for label, href in SUB_NAV)
    return (
        f'<h1 class="mc-m-title">Machine</h1><nav class="mc-m-sub" aria-label="Machine">{links}</nav>'
        + needs_fixing(needs_model(snapshot))
    )
