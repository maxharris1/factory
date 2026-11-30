"""The new Mission Control shell (#2234): its eight addresses, its top bar and nav.

Each page is framed like a live page (`shell.document`) and reuses the live
top bar's ids, so the link state, age, band, freshness bar and status line
run here with no script change. The top bar draws no attention strip and no
usage chip: the Inbox count replaces the strip.
"""

from __future__ import annotations

from typing import NamedTuple

from lib.dashboard_pages.cockpit import inbox_tickets
from lib.dashboard_pages.common import _e, duration
from lib.dashboard_pages.shell import _band, document, px_strip
from lib.dashboard_pages.tickets import board
from lib.dashboard_static import read_asset

SHIPPED_WINDOW_SECONDS = 24 * 3600

CSS = read_asset("css/mc_shell.css")
SCRIPT = read_asset("js/mc_shell.js").replace("__MC_SHIPPED_WINDOW__", str(SHIPPED_WINDOW_SECONDS))


class McPage(NamedTuple):
    name: str
    key: str
    label: str
    nav: str
    pulse: bool = True


class Slowest(NamedTuple):
    stage: str
    waiting: int
    seconds: int
    runner: bool


class Pulse(NamedTuple):
    working: int
    waiting: int
    shipped: int
    slowest: Slowest | None
    you: int
    driver: int | None
    down: int | None


MC_NAV = (
    ("floor", "Floor", "floor.html"),
    ("inbox", "Inbox", "inbox.html"),
    ("tickets", "Tickets", "tickets.html"),
    ("report", "Report", "report.html"),
    ("machine", "Machine", "machine.html"),
)

MC_PAGES = (
    McPage("floor.html", "floor", "Floor", "floor", pulse=False),
    McPage("inbox.html", "inbox", "Inbox", "inbox"),
    McPage("backlog.html", "backlog", "Backlog", "tickets"),
    McPage("tickets.html", "tickets", "Tickets", "tickets"),
    McPage("story.html", "story", "Story", "tickets"),
    McPage("report.html", "report", "Report", "report"),
    McPage("machine.html", "machine", "Machine", "machine"),
    McPage("accounts.html", "accounts", "Accounts", "machine"),
)


def driver_waiting(snapshot: dict) -> int | None:
    rows = snapshot.get("driver_inbox")
    if not isinstance(rows, list):
        return None
    return len(rows) + ((snapshot.get("attention") or {}).get("driver") or {}).get("more", 0)


def _stage(name: str, ages: list[int | None], runner: bool = False) -> Slowest | None:
    known = sorted(age for age in ages if age is not None)
    return Slowest(name, len(ages), known[(len(known) - 1) // 2], runner) if known else None


def _slowest(snapshot: dict, columns: list[dict]) -> Slowest | None:
    stages = [_stage(col["name"], [card["ticket"].get("state_age_seconds") for card in col["cards"]
                                   if card["kind"] not in ("live", "stale")]) for col in columns]
    ci = [card for card in snapshot["ci_lane"]["cards"].values() if card["wait"]]
    stages.append(_stage("CI", [card["wait"]["waiting_seconds"] for card in ci],
                         all(card["status"] == "queued" for card in ci)))
    return max(filter(None, stages), key=lambda stage: stage.seconds, default=None)


def pulse_model(snapshot: dict) -> Pulse:
    tickets = board(snapshot)
    columns = [col for col in tickets["columns"] if col["phase"] != "Stop"]
    health = snapshot.get("health") or {}
    rows = [row for row in health.get("components") or [] if row.get("configured") is not False]
    return Pulse(
        working=len(snapshot["running"]),
        waiting=sum(card["kind"] not in ("live", "stale") for col in columns for card in col["cards"]),
        shipped=sum(card["ago"] is not None and 0 <= card["ago"] <= SHIPPED_WINDOW_SECONDS
                    for card in tickets["shelf"]["tiles"]),
        slowest=_slowest(snapshot, columns),
        you=len(inbox_tickets(snapshot)),
        driver=driver_waiting(snapshot),
        down=sum(row["state"] == "down" for row in rows) if health.get("known") else None,
    )


def _pulse(snapshot: dict) -> str:
    pulse = pulse_model(snapshot)
    links = [
        ("working", "floor.html", f"<b>{pulse.working}</b> working"),
        ("waiting", "floor.html", f"<b>{pulse.waiting}</b> waiting"),
        ("shipped", "tickets.html", f"<b>{pulse.shipped}</b> shipped in 24h"),
    ]
    if pulse.slowest:
        stage = pulse.slowest
        runner = " for a runner" if stage.runner else ""
        links.append(("slowest", "floor.html", f"slowest point: {_e(stage.stage)} · <b>{stage.waiting}</b> waiting "
                                               f"<b>{_e(duration(stage.seconds))}</b>{runner}"))
    links.append(("you", "inbox.html", f"you <b>{pulse.you}</b>"))
    if pulse.driver is not None:
        links.append(("driver", "inbox.html", f"driver <b>{pulse.driver}</b>"))
    machine = "unknown" if pulse.down is None else f"<b>{pulse.down}</b> down" if pulse.down else "ok"
    links.append(("machine", "machine.html", f"machine {machine}"))
    sep = '<span class="mc-sep" aria-hidden="true"> · </span>'
    return (
        '<nav class="mc-pulse" id="mc-pulse" aria-label="Pulse">'
        + sep.join(f'<a href="{href}" data-metric="{metric}">{text}</a>' for metric, href, text in links)
        + "</nav>"
    )


def _inbox_link(count: int) -> str:
    say = f", {count} waiting on you" if count else ""
    hidden = "" if count else " hidden"
    return (
        f'Inbox<span class="vh" id="mc-inbox-say">{say}</span>'
        f'<span class="mc-n" id="mc-inbox-n"{hidden} aria-hidden="true">{count}</span>'
    )


def _mc_topbar(snapshot: dict, page: McPage) -> str:
    count = len(inbox_tickets(snapshot))
    current = ' aria-current="page"'
    links = "".join(
        f'<a href="{href}"{current if key == page.nav else ""}>'
        f'{_inbox_link(count) if key == "inbox" else label}</a>'
        for key, label, href in MC_NAV
    )
    return (
        '<header class="topbar" id="topbar"><div class="top-row">'
        '<a class="brand mc-brand" href="floor.html"><span>Factory <b>Mission Control</b></span>'
        f'<span class="caret" id="caret" aria-hidden="true">{px_strip("caret", state="link-boot", height=12)}'
        "</span></a>"
        f'<nav class="mc-nav" id="mc-nav" aria-label="Pages">{links}</nav>'
        '<div class="link boot" id="link" role="status" aria-live="polite">'
        '<span class="dot" aria-hidden="true"></span>'
        '<span id="link-text">STATIC SNAPSHOT</span></div>'
        f'<div class="meta">snapshot <span id="age">{_e(snapshot["generated_at"])}</span>'
        ' · <span id="clock"></span> · read-only, redacted</div>'
        "</div>"
        f'<div class="band" id="band">{_band(snapshot)}</div>'
        '<div class="fresh-bar" id="fresh-bar" hidden><span class="fresh-blk" aria-hidden="true"></span>'
        '<b id="fresh-head" aria-hidden="true"></b><span id="fresh-text" aria-hidden="true"></span>'
        '<span class="vh" id="fresh-say" role="alert"></span></div>'
        f"{_pulse(snapshot) if page.pulse else ''}"
        "</header>"
    )


def mc_page(snapshot: dict, page: McPage) -> str:
    main = f'<h1 class="vh">{_e(page.label)}</h1><p class="empty">This screen is not built yet.</p>'
    return document(snapshot, page.key, page.label, _mc_topbar(snapshot, page), main)
