"""The new Mission Control shell (#2234): its eight addresses, its top bar and nav.

Each page is framed like a live page (`document`) and reuses the live
top bar's ids, so the link state, age, band, freshness bar and status line
run here with no script change. The top bar draws no attention strip and no
usage chip: the Inbox count replaces the strip.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import NamedTuple

from lib import dashboard_accounts
from lib.dashboard_pages import accounts, backlog, machine, report, tickets2
from lib.dashboard_pages.common import _e, _span, duration, px_strip
from lib.dashboard_pages.inbox import driver_waiting, inbox_main, machine_down, yours_waiting
from lib.dashboard_pages.machine import _BUDGET_STATE, _POLL_STATE, version_drift
from lib.dashboard_pages.slots import lane_devices
from lib.dashboard_pages.story import story_main
from lib.dashboard_static import read_asset
from lib.health import CODE_COMPONENTS
from lib.machines_yml import ACCOUNT_ID, DEVICE_NAME, EXTERNAL

SHIPPED_WINDOW_SECONDS = 24 * 3600
MAINS = {"inbox": inbox_main, "backlog": backlog.backlog_main, "machine": machine.main, "accounts": accounts.main,
         "story": story_main}


class McPage(NamedTuple):
    name: str
    key: str
    label: str
    nav: str
    pulse: bool = True
    main: Callable[[dict], str] | None = None
    css: str = ""
    script: str = ""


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
    ("floor", "Floor", "index.html"),
    ("inbox", "Inbox", "inbox.html"),
    ("tickets", "Tickets", "tickets.html"),
    ("report", "Report", "report.html"),
    ("machine", "Machine", "machine.html"),
)

MC_TABS = tuple(entry for entry in MC_NAV if entry[0] != "report")

MC_PAGES = (
    McPage("index.html", "floor", "Floor", "floor", pulse=False),
    McPage("inbox.html", "inbox", "Inbox", "inbox"),
    McPage("backlog.html", "backlog", "Backlog", "tickets", main=backlog.backlog_main, css=backlog.CSS,
           script=backlog.SCRIPT),
    McPage("tickets.html", "tickets", "Tickets", "tickets",
           main=tickets2.render_main, css=tickets2.CSS, script=tickets2.SCRIPT),
    McPage("ticket.html", "story", "Story", "tickets"),
    McPage("report.html", "report", "Report", "report",
           main=report.render_main, css=report.CSS, script=report.SCRIPT),
    McPage("machine.html", "machine", "Machine", "machine"),
    McPage("accounts.html", "accounts", "Accounts", "machine", css=accounts.CSS, script=accounts.SCRIPT),
)

BUILT_SCREENS = frozenset(p.name for p in MC_PAGES if p.main is not None)
CSS = read_asset("css/mc_shell.css") + "".join(p.css for p in MC_PAGES)
SCRIPT = (
    read_asset("js/mc_shell.js")
    .replace("__MC_SHIPPED_WINDOW__", str(SHIPPED_WINDOW_SECONDS))
    .replace("__MC_ACCOUNT_ID__", ACCOUNT_ID.pattern)
    .replace("__MC_DEVICE_NAME__", DEVICE_NAME.pattern)
    .replace("__MC_EXTERNAL__", EXTERNAL)
    + "".join(p.script for p in MC_PAGES)
)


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
    tickets = tickets2.board(snapshot)
    columns = [col for col in tickets["columns"] if col["phase"] != "Stop"]
    return Pulse(
        working=len(snapshot["running"]),
        waiting=sum(card["kind"] not in ("live", "stale") for col in columns for card in col["cards"]),
        shipped=sum(card["ago"] is not None and 0 <= card["ago"] <= SHIPPED_WINDOW_SECONDS
                    for card in tickets["shelf"]["tiles"]),
        slowest=_slowest(snapshot, columns),
        you=yours_waiting(snapshot),
        driver=driver_waiting(snapshot),
        down=machine_down(snapshot),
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


def document(snapshot: dict, page: str, label: str, topbar: str, main: str, tail: str = "") -> str:
    """A whole page around its top bar and main: the head, skip link, status line and script."""
    refresh = int(snapshot["refresh_seconds"])
    return "\n".join(
        [
            "<!doctype html>",
            '<html lang="en"><head><meta charset="utf-8">',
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


BLOCK = '<span class="mc-blk" aria-hidden="true"></span>'


def _pulse_link(metric: str, href: str, text: str, cls: str = "") -> str:
    cls = f' class="{cls}"' if cls else ""
    return f'<a{cls} href="{href}" data-metric="{metric}">{text}</a>'


def _pulse(pulse: Pulse, account_count: int) -> str:
    lead = [
        _pulse_link("working", "index.html", f"<b>{pulse.working}</b> working"),
        _pulse_link("waiting", "index.html", f"<b>{pulse.waiting}</b> waiting"),
        _pulse_link("shipped", "tickets.html", f"<b>{pulse.shipped}</b> shipped in 24h"),
    ]
    if pulse.slowest:
        stage = pulse.slowest
        runner = " for a runner" if stage.runner else ""
        lead.append(_pulse_link("slowest", "index.html", f"{BLOCK}slowest point: {_e(stage.stage)} · {stage.waiting} "
                                                         f"waiting {_e(duration(stage.seconds))}{runner}"))
    return ('<nav class="mc-pulse" id="mc-pulse" aria-label="Pulse">'
            + "".join(lead) + _waits(pulse, account_count) + "</nav>")


def _waits(pulse: Pulse, account_count: int = 0) -> str:
    waits = [_pulse_link("you", "inbox.html", f"you <b>{pulse.you}</b>", "hot" if pulse.you else "")]
    if pulse.driver is not None:
        waits.append(_pulse_link("driver", "inbox.html", f"driver <b>{pulse.driver}</b>"))
    if pulse.down:
        waits.append(_pulse_link("machine", "machine.html", f"{BLOCK}machine <b>{pulse.down} down</b>", "down"))
    else:
        waits.append(_pulse_link("machine", "machine.html", f"machine {'unknown' if pulse.down is None else 'ok'}"))
    if account_count:
        waits.append(_pulse_link("accounts", "accounts.html", f"accounts <b>{account_count}</b>", "hot"))
    return '<span class="mc-waits"><span class="mc-waits-on">waits on</span>' + "".join(waits) + "</span>"


def _inbox_badge(count: int) -> str:
    say = f", {count} waiting on you" if count else ""
    hidden = "" if count else " hidden"
    return (
        f'<span class="vh" id="mc-inbox-say">{say}</span>'
        f'<span class="mc-n" id="mc-inbox-n"{hidden} aria-hidden="true">{count}</span>'
    )


def _count(ident: str, count: int, say: str) -> str:
    hidden = "" if count else " hidden"
    return (
        f'<b id="mc-tab-{ident}-n"{hidden} aria-hidden="true">{count}</b>'
        f'<span class="vh" id="mc-tab-{ident}-say">{say if count else ""}</span>'
    )


def _mc_tabs(pulse: Pulse, page: McPage) -> str:
    down = pulse.down or 0
    counts = {
        "inbox": ("", _count("inbox", pulse.you, f", {pulse.you} waiting on you")),
        "machine": (" down" if down else "", _count("down", down, f", {down} down")),
    }
    tabs = []
    for key, label, href in MC_TABS:
        cls, count = counts.get(key, ("", ""))
        current = ' aria-current="page"' if key == page.nav else ""
        tabs.append(f'<a class="mc-tab{cls}" id="mc-tab-{key}" href="{href}"{current}>{label}{count}</a>')
    return '<nav class="mc-tabs" aria-label="Screens">' + "".join(tabs) + "</nav>"


def _mc_topbar(snapshot: dict, page: McPage, pulse: Pulse, line: str) -> str:
    current = ' aria-current="page"'
    account_count = dashboard_accounts.attention_count(snapshot.get("accounts") or [])
    badges = {"inbox": _inbox_badge(pulse.you), "machine": machine.attention_badge("mc-machine", account_count)}
    links = "".join(
        f'<a href="{href}"{current if key == page.nav else ""}>'
        f'{label}{badges.get(key, "")}</a>'
        for key, label, href in MC_NAV
    )
    return (
        '<header class="topbar" id="topbar"><div class="top-row mc-row">'
        '<a class="brand mc-brand" href="index.html"><span>Factory <b>Mission Control</b></span>'
        f'<span class="caret" id="caret" aria-hidden="true">{px_strip("caret", state="link-boot", height=12)}'
        "</span></a>"
        f'<nav class="mc-nav" id="mc-nav" aria-label="Pages">{links}</nav>'
        '<a class="mc-find" id="mc-find" href="tickets.html?focus=search" aria-keyshortcuts="/">'
        'Find a ticket<kbd aria-hidden="true">/</kbd></a>'
        '<div class="link boot" id="link" role="status" aria-live="polite">'
        '<span class="dot" aria-hidden="true"></span>'
        '<span id="link-text">STATIC SNAPSHOT</span></div>'
        f'<div class="meta">snapshot <span id="age">{_e(snapshot["generated_at"])}</span></div>'
        "</div>"
        f'<div class="band" id="band">{_band(snapshot)}</div>'
        '<div class="fresh-bar" id="fresh-bar" hidden><span class="fresh-blk" aria-hidden="true"></span>'
        '<b id="fresh-head" aria-hidden="true"></b><span id="fresh-text" aria-hidden="true"></span>'
        '<span class="vh" id="fresh-say" role="alert"></span></div>'
        f"{_pulse(pulse, account_count) if page.pulse else line}"
        "</header>"
    )


def _not_built(page: McPage) -> str:
    return f'<h1 class="vh">{_e(page.label)}</h1><p class="empty mc-todo">This screen is not built yet.</p>'


def mc_page(snapshot: dict, page: McPage, line: str = "") -> str:
    pulse = pulse_model(snapshot)
    if page.key in MAINS:
        main = MAINS[page.key](snapshot)
    elif page.main is not None:
        main = f'<h1 class="vh">{_e(page.label)}</h1>{page.main(snapshot)}'
    else:
        main = _not_built(page)
    return document(snapshot, page.key, page.label, _mc_topbar(snapshot, page, pulse, line), main,
                    tail=_mc_tabs(pulse, page))


STATUS_LINKS: dict[str, str] = {
    "poll": "machine.html#mc-plumb",
    "poll-errors": "machine.html#mc-plumb",
    "linear": "machine.html#mc-plumb",
    "webhook": "machine.html#mc-plumb",
    "feeder": "backlog.html#backlog",
    "components": "machine.html#mc-devices",
    "version": "machine.html#mc-devices",
    "ok-count": "machine.html#mc-plumb",
}

STATUS_ABSENT_LINK: str = "backlog.html#backlog"


def shell_table() -> dict:
    """What the page script's shell needs from here (SHELL in SCRIPT)."""
    return {"links": STATUS_LINKS, "absent": STATUS_ABSENT_LINK, "code": sorted(CODE_COMPONENTS)}


def _segment(key: str, text: str, state: str | None = None, label: str | None = None,
             age: object = None, prefix: str | None = None, href: str | None = None) -> dict:
    return {"key": key, "label": label, "text": text, "state": state,
            "href": href or STATUS_LINKS.get(key), "age": age, "prefix": prefix}


def _fmt_count(value: object) -> str:
    return f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else str(value)


def status_segments(snapshot: dict) -> list[dict]:
    """The status line, one segment per figure, each computed from the
    snapshot: devices, their slots summed and queue (plain), then the vitals
    with a state (ok, warn, bad, muted) and a link, then the count of ok
    vitals. Mirrors statusSegments in SCRIPT."""
    out = []
    devices, _ = lane_devices(snapshot)
    for device in devices:
        if not device["enabled"] or device["placeholder"]:
            value = "off"
        else:
            value = f'{device["used"]}/{"—" if device["slot_max"] is None else device["slot_max"]}'
        out.append(_segment(f'device:{device["name"]}', value, label=str(device["name"])))
    live = [device for device in devices if device["enabled"] and not device["placeholder"]]
    caps = [device["slot_max"] for device in live]
    total = sum(caps) if caps and None not in caps else "—"
    out.append(_segment("slots", f'{sum(device["used"] for device in live)}/{total}', label="slots"))
    out.append(_segment("queue", _fmt_count(snapshot["queue"]["totals"]["queued"]), label="queue"))
    poller = snapshot["poller"]
    health = poller.get("health") or {"state": "unknown"}
    label, cls = _POLL_STATE.get(health["state"], _POLL_STATE["unknown"])
    poll = f"poll {label.lower()}"
    cycle = health.get("last_cycle_age_seconds")
    if cycle is None:
        out.append(_segment("poll", poll, cls))
    else:
        out.append(_segment("poll", f"{poll} · {duration(cycle)}", cls, age=cycle, prefix=f"{poll} · "))
    errors = (poller.get("errors") or {}).get("last_hour") or 0
    plural = "" if errors == 1 else "s"
    out.append(_segment("poll-errors", f"{_fmt_count(errors)} poll error{plural} / 1 h", "bad" if errors else "ok"))
    budget = poller.get("linear_budget") or {"state": "ok"}
    blabel, bcls = _BUDGET_STATE.get(budget["state"], ("OTHER", "muted"))
    out.append(_segment("linear", f"linear {blabel.lower()}", bcls))
    webhook = poller.get("linear_webhook")
    if not webhook:
        out.append(_segment("webhook", "no webhook", "muted", href=STATUS_ABSENT_LINK))
    elif webhook.get("last_received_age_seconds") is None:
        out.append(_segment("webhook", "webhook never",
                            "bad" if webhook.get("warning") is not None else "warn"))
    else:
        age = webhook["last_received_age_seconds"]
        out.append(_segment("webhook", f"webhook {duration(age)}",
                            "bad" if webhook.get("warning") is not None else "ok",
                            age=age, prefix="webhook "))
    feeder = snapshot.get("feeder")
    if not feeder:
        out.append(_segment("feeder", "no feeder", "muted", href=STATUS_ABSENT_LINK))
    else:
        failing = any(item.get("state") == "error" for item in feeder.get("items") or [])
        out.append(_segment("feeder", f"feeder {_fmt_count(feeder['fed'])} fed", "bad" if failing else "ok"))
    components = snapshot.get("health") or {}
    rows = [row for row in components.get("components") or [] if row.get("configured") is not False]
    down = any(row["state"] == "down" for row in rows)
    if not components.get("known"):
        out.append(_segment("components", "components unknown",
                            "bad" if components.get("error") or down else "muted"))
    else:
        up = sum(1 for row in rows if row["state"] == "up")
        out.append(_segment("components", f"{up} / {len(rows)} up",
                            "bad" if down else "warn" if up < len(rows) else "ok"))
    drift = version_drift(components)
    if drift["newest"] == "unknown":
        out.append(_segment("version", "version unknown", "warn"))
    else:
        behind = len(drift["behind"])
        out.append(_segment("version", f'{drift["newest"][:7]} · {behind} behind',
                            "warn" if behind else "ok"))
    ok = sum(1 for seg in out if seg["state"] == "ok")
    if ok:
        out.append(_segment("ok-count", f"{ok} ok", "ok"))
    return out
