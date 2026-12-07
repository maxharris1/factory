"""The shell every page shares (#139): TopBar, header band, attention strip, status line,
the panels per page and the page frame."""

from __future__ import annotations

import math
from typing import NamedTuple

from lib.dashboard_telemetry import TELEMETRY_CSS
from lib.pr_title import label
from lib.dashboard_pages.activity import _ATTENTION, _attention, _attention_key, _health_link, _relay
from lib.dashboard_pages.cockpit import _needs_max
from lib.dashboard_pages.common import (  # noqa: F401
    _PX_BAD, _PX_HEX, _PX_LINK, PX_ACTIONS, PX_BOT_TINTS, PX_BROKEN, PX_EFFECTS, PX_FALLBACK, PX_ONESHOTS, PX_SCRIPT,
    PX_STATE, _chip, _e, _fixed3, _px_progress, _span, _ticket, px_frame, px_job_strip, px_script, px_state,
    px_strip, px_table, ticket_page_href,
)
from lib.dashboard_pages.counts import _counts
from lib.dashboard_pages.efficiency import _jobs_lifetime, balance_row, headroom_row, middle_row, top_row
from lib.dashboard_pages.evals import _evals
from lib.dashboard_pages.lanes import _intake, _just_happened, lane_devices, _lanes
from lib.dashboard_pages.mc_shell import (  # noqa: F401
    STATUS_ABSENT_LINK, STATUS_LINKS, _fmt_count as _count, _segment, shell_table, status_segments,
)
from lib.dashboard_pages.routing import _routing
from lib.dashboard_pages.routing_editor import _routing_editor
from lib.dashboard_pages.settings import _accounts, _settings
from lib.dashboard_pages.system import (
    _broken, _components, _disk, _log_row, _no_waiter, _rules, _versions,
)
from lib.dashboard_pages.ticket_detail import _ticketview
from lib.dashboard_pages.tickets import _board, _tickets
from lib.dashboard_pages.usage_chip import _usage_chip
from lib.dashboard_static import read_asset


CSS = read_asset("css/shell.css")


CSS_NAV = read_asset("css/shell_nav.css")


CSS_PX = read_asset("css/shell_px.css")


SCRIPT = read_asset("js/shell.js")


# --- server-side rendering ----------------------------------------------------------
#
# Each page's panels are rendered on the server with the same markup the script
# builds, so a page reads the same without script (it then reloads every
# refresh_seconds) and the script only has to replace their contents.

# In nav order (#78).
NAV_PAGES = ("index.html", "job.html", "activity.html", "efficiency.html", "health.html")


LIVE_PAGES = (*NAV_PAGES, "evals.html", "settings.html", "ticket.html")


_NAV_PARENT = {"evals.html": "efficiency.html", "settings.html": "health.html", "ticket.html": "job.html"}


_PAGE_NAMES = {
    "index.html": ("main", "Lanes"),
    "job.html": ("job", "Tickets"),
    "activity.html": ("activity", "Activity"),
    "efficiency.html": ("efficiency", "Efficiency"),
    "evals.html": ("evals", "Evals"),
    "health.html": ("health", "System"),
    "settings.html": ("settings", "Settings"),
    "ticket.html": ("ticket", "Ticket"),
}


# --- the shell on every page (#139) -----------------------------------------------------
#
# The TopBar (brand and its caret, nav, link state, snapshot meta), the header
# band, the attention strip and the status line. Each has a script twin in
# SCRIPT that builds the same markup from status.json.


def _topbar(snapshot: dict, page: str) -> str:
    current = ' aria-current="page"'
    home = _NAV_PARENT.get(page, page)
    links = "".join(
        f'<a href="{name}"{current if name == home else ""}>{_PAGE_NAMES[name][1]}</a>' for name in NAV_PAGES
    )
    return (
        '<header class="topbar" id="topbar"><div class="top-row">'
        '<div class="brand"><span>Factory <b>Mission Control</b></span>'
        f'<span class="caret" id="caret" aria-hidden="true">{px_strip("caret", state="link-boot", height=12)}'
        "</span></div>"
        f'<nav class="nav" id="nav" aria-label="Pages">{links}</nav>'
        f"{_usage_chip(snapshot)}"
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
        f"{_attention_strip(snapshot, page)}"
        "</header>"
    )


def header_load(snapshot: dict) -> float:
    """Running / total slots over the enabled, non-placeholder devices that
    have a slot_max (the header band's brightness), 0 with no slots."""
    devices, _ = lane_devices(snapshot)
    used = total = 0
    for device in devices:
        if device["enabled"] and not device["placeholder"] and device["slot_max"]:
            used += device["used"]
            total += device["slot_max"]
    return max(0.0, min(1.0, used / total)) if total else 0.0


def _band(snapshot: dict) -> str:
    return px_strip("band", state="band", load=header_load(snapshot), height=24)


_TONE_RANK = {"bad": 0, "warn": 1}


class Tally(NamedTuple):
    kind: str
    n: int
    tone: str


def _tone_rank(kind: str) -> int:
    return _TONE_RANK.get(_ATTENTION.get(kind), 2)


def strip_model(items: list[dict]) -> dict:
    count = len(items)
    need = " needs attention" if count == 1 else " need attention"
    counts: dict[str, int] = {}
    for row in items:
        counts[row["kind"]] = counts.get(row["kind"], 0) + 1
    tally = sorted(
        (Tally(kind, n, _ATTENTION.get(kind, "muted")) for kind, n in counts.items()),
        key=lambda entry: (_tone_rank(entry.kind), -entry.n),
    )

    def worse(pair: tuple[int, dict]) -> tuple:
        index, row = pair
        age = row.get("age_seconds")
        aged = isinstance(age, (int, float)) and not isinstance(age, bool) and math.isfinite(age)
        return (_tone_rank(row["kind"]), 0 if aged else 1, -age if aged else 0, index)

    worst = [row for _, row in sorted(enumerate(items), key=worse)[:2]]
    largest = sorted(tally, key=lambda entry: -entry.n)[:2]
    rest = count - sum(t.n for t in largest)
    return {
        "count": count,
        "need": need,
        "tally": tally,
        "worst": worst,
        "more": count - len(worst),
        "short": " · ".join([f"{t.n} {t.kind}" for t in largest] + ([f"+{rest}"] if rest else [])),
        "label": f"{count}{need}: " + ", ".join(f"{t.n} {t.kind}" for t in tally) + ". Open Activity.",
    }


def _attention_strip(snapshot: dict, page: str) -> str:
    items = (snapshot.get("attention") or {}).get("items") or []
    root = '<div class="attn" id="attention-strip" role="region" aria-label="Needs attention"'
    if not items:
        return f"{root} hidden></div>"
    model = strip_model(items)

    def blk(key: str) -> str:
        return (f'<span class="attn-blk" aria-hidden="true">'
                f'{px_strip(key, state="attention", height=16)}</span>')

    def count(href: str) -> str:
        return (f'<a class="attn-count" href="{href}">'
                f'<b id="attention-count">{model["count"]}</b>{_span(None, model["need"])}</a>')

    if page == "activity.html":
        return (f'{root}><div class="attn-here">{blk("attention")}{count("#attention")}'
                f'{_span("attn-below", "listed below")}</div></div>')
    def item(row: dict) -> str:
        if row.get("component"):
            href, who = _health_link(row.get("link")), row["component"]
        else:
            href, who = ticket_page_href(row), _ticket(row)
        return (
            f'<div class="attn-item" data-attn="{_e(_attention_key(row))}">'
            + _chip(row["kind"], _ATTENTION.get(row["kind"], "muted"))
            + f'<a class="attn-who" href="{_e(href)}">{_e(who)}</a>'
            + _span("attn-what", row["detail"])
            + "</div>"
        )

    tally = '<span aria-hidden="true">·</span>'.join(
        _span(f"attn-n {tone}", f"{n} {kind}") for kind, n, tone in model["tally"])
    more = (f'<a class="attn-more" href="activity.html#attention">+{model["more"]} more →</a>'
            if model["more"] else "")
    return (
        f'{root}><div class="attn-row"><div class="attn-head">{blk("attention")}'
        f'{count("activity.html#attention")}</div>'
        f'<div class="attn-tally">{tally}</div><span class="attn-rule" aria-hidden="true"></span>'
        + "".join(item(row) for row in model["worst"])
        + f'{more}</div>'
        f'<a class="attn-phone" href="activity.html#attention" aria-label="{_e(model["label"])}">'
        f'{blk("attention-phone")}<b>{_e(str(model["count"]) + model["need"])}</b>'
        f'{_span("attn-short", model["short"])}<span class="attn-go" aria-hidden="true">→</span></a></div>'
    )


def _statusline(snapshot: dict) -> str:
    parts = ['<span class="sl-brand">factory</span>']
    filled = False
    for seg in status_segments(snapshot):
        if seg["state"] is None:
            queue = seg["key"] == "queue"
            label = f'<span class="sl-k" data-short="q">{_e(seg["label"])}</span>' if queue else _span("sl-k", seg["label"])
            parts.append(
                f'<span class="{"sl-seg sl-queue" if queue else "sl-seg"}" data-seg="{_e(seg["key"])}">'
                f'{label}{_span("sl-v", seg["text"])}</span>'
            )
            continue
        if not filled:
            parts.append(
                '<span class="sl-fill"></span><span class="sl-age" data-seg="age" hidden>'
                '<span class="blk" aria-hidden="true"></span><span class="sl-t" data-short=""></span></span>'
            )
            filled = True
        parts.append(
            f'<a class="sl-vital {seg["state"]}" href="{_e(seg["href"])}" data-seg="{_e(seg["key"])}">'
            f'<span class="blk" aria-hidden="true"></span>{_span(None, seg["text"])}'
            f'{_span("vh", ", " + seg["state"])}</a>'
        )
    return f'<footer class="statusline" id="statusline" aria-label="Status line">{"".join(parts)}</footer>'


_PANELS = {
    "index.html": (_counts, _needs_max, _intake, _lanes, _just_happened),
    "activity.html": (_attention, _relay),
    "efficiency.html": (headroom_row, balance_row, top_row, middle_row, _jobs_lifetime),
    "evals.html": (_evals,),
    "health.html": (_broken, _components, _versions, _disk, _log_row, _settings, _accounts, _routing, _routing_editor, _rules, _no_waiter),
    "job.html": (_board, _tickets),
    "settings.html": (_settings, _accounts),
    "ticket.html": (_ticketview,),
}


def _page(snapshot: dict, name: str) -> str:
    page, label = _PAGE_NAMES[name]
    panels = "".join(draw(snapshot) for draw in _PANELS[name])
    heading = "" if name == "ticket.html" else f'<h1 class="vh">{_e(label)}</h1>'
    return document(snapshot, page, label, _topbar(snapshot, name), heading + panels)


def document(snapshot: dict, page: str, label: str, topbar: str, main: str, tail: str = "") -> str:
    """A whole page around its top bar and main: the head, skip link, status line and script."""
    refresh = int(snapshot["refresh_seconds"])
    return "\n".join(
        [
            "<!doctype html>",
            '<html lang="en"><head><meta charset="utf-8">',
            # Without script the page reloads itself; with script it polls
            # status.json and never reloads.
            f'<noscript><meta http-equiv="refresh" content="{refresh}"></noscript>',
            '<meta name="viewport" content="width=device-width,initial-scale=1">',
            '<meta name="robots" content="noindex">',
            '<meta name="color-scheme" content="dark">',
            f"<title>factory mission control · {label.lower()}</title>",
            '<link rel="stylesheet" href="/app.css"></head>',
            f'<body data-page="{page}" '
            f'data-generated="{float(snapshot["generated_at_epoch"])!r}" '
            f'data-refresh="{refresh}">',
            '<a class="skip" id="skip" href="#hud">Skip to content</a>',
            topbar,
            f'<main id="hud" tabindex="-1">{main}</main>',
            _statusline(snapshot),
            *([tail] if tail else []),
            '<script src="/app.js" defer></script>',
            "</body></html>",
        ]
    ) + "\n"
