"""The new Mission Control shell (#2234): its eight addresses, its top bar and nav.

Each page is framed like a live page (`shell.document`) and reuses the live
top bar's ids, so the link state, age, band, freshness bar and status line
run here with no script change. The top bar draws no attention strip and no
usage chip: the Inbox count replaces the strip.
"""

from __future__ import annotations

from typing import NamedTuple

from lib.dashboard_pages.cockpit import inbox_tickets
from lib.dashboard_pages.common import _e
from lib.dashboard_pages.shell import _band, document, px_strip
from lib.dashboard_static import read_asset

CSS = read_asset("css/mc_shell.css")
SCRIPT = read_asset("js/mc_shell.js")


class McPage(NamedTuple):
    name: str
    key: str
    label: str
    nav: str


MC_NAV = (
    ("floor", "Floor", "floor.html"),
    ("inbox", "Inbox", "inbox.html"),
    ("tickets", "Tickets", "tickets.html"),
    ("report", "Report", "report.html"),
    ("machine", "Machine", "machine.html"),
)

MC_PAGES = (
    McPage("floor.html", "floor", "Floor", "floor"),
    McPage("inbox.html", "inbox", "Inbox", "inbox"),
    McPage("backlog.html", "backlog", "Backlog", "tickets"),
    McPage("tickets.html", "tickets", "Tickets", "tickets"),
    McPage("story.html", "story", "Story", "tickets"),
    McPage("report.html", "report", "Report", "report"),
    McPage("machine.html", "machine", "Machine", "machine"),
    McPage("accounts.html", "accounts", "Accounts", "machine"),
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
        "</header>"
    )


def mc_page(snapshot: dict, page: McPage) -> str:
    main = f'<h1 class="vh">{_e(page.label)}</h1><p class="empty">This screen is not built yet.</p>'
    return document(snapshot, page.key, page.label, _mc_topbar(snapshot, page), main)
