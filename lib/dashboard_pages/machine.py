"""The Machine page (#2458): its frame and the Needs fixing panel.

`needs_model` turns the snapshot's health into faults, one per kind in
`FAULTS` order; `renderMachine` in `js/machine.js` is the twin and draws the
same panel from `status.json` on every poll.
"""

from __future__ import annotations

from typing import Callable, NamedTuple

from lib.dashboard_pages.common import _e, _panel, _span
from lib.dashboard_pages.system import broken_items
from lib.dashboard_static import read_asset

CSS = read_asset("css/machine.css")
SCRIPT = read_asset("js/machine.js")


class Fault(NamedTuple):
    kind: str
    title: str
    facts: tuple[tuple[str, str], ...]


class Needs(NamedTuple):
    known: bool
    error: str | None
    faults: tuple[Fault, ...]


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _down(items: list[dict]) -> Fault | None:
    facts = tuple((f"{item['what']} on {item['device']}", item["reason"]) for item in items if item["kind"] == "down")
    return Fault("down", f"{_plural(len(facts), 'component')} down", facts) if facts else None


FAULTS: dict[str, Callable[[list[dict]], Fault | None]] = {"down": _down}

SUB_NAV = (
    ("Health and devices", "machine.html"),
    ("Accounts", "accounts.html"),
    ("Routing", "accounts.html#routing"),
    ("Rules", "accounts.html#rules"),
)


def needs_model(snapshot: dict) -> Needs:
    health = snapshot.get("health") or {}
    items = broken_items(health)
    faults = tuple(fault for build in FAULTS.values() if (fault := build(items)))
    return Needs(bool(health.get("known")), health.get("error") or None, faults)


def _fault(fault: Fault) -> str:
    facts = "".join(f"<li>{_span('mc-m-what', what)}{_span('mc-m-why', why)}</li>" for what, why in fault.facts)
    return f'<div class="mc-m-fault"><h3>{_e(fault.title)}</h3><ul class="mc-m-facts">{facts}</ul></div>'


def needs_fixing(needs: Needs) -> str:
    if not needs.known:
        line = f"Health is unknown: {_e(needs.error)}." if needs.error else "Health is unknown."
        return _panel("mc-fix", "Needs fixing", f'<p class="empty">{line}</p>')
    if not needs.faults:
        return _panel("mc-fix", "Needs fixing", '<p class="empty">Nothing needs fixing.</p>')
    count = sum(len(fault.facts) for fault in needs.faults)
    return _panel("mc-fix", "Needs fixing", "".join(map(_fault, needs.faults)), count=count, count_cls="count bad")


def main(snapshot: dict) -> str:
    current = ' aria-current="page"'
    links = "".join(f'<a href="{_e(href)}"{current if href == "machine.html" else ""}>{_e(label)}</a>'
                    for label, href in SUB_NAV)
    return (
        f'<h1>Machine</h1><nav class="mc-m-sub" aria-label="Machine">{links}</nav>'
        + needs_fixing(needs_model(snapshot))
    )
