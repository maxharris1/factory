"""The Backlog gate model (#2442) and page (#2494): one row per blocker, what it starts, and who can clear it.

Who can clear a gate follows SPEC section 7, one resolver per row of its table.
"""

from __future__ import annotations

import json
import re
from typing import Callable, NamedTuple

from lib.dashboard_pages.cockpit import inbox_tickets
from lib.dashboard_pages.common import _e, _panel, ticket_page_href
from lib.dashboard_pages.shell import px_strip
from lib.dashboard_static import read_asset

CSS = read_asset("css/backlog.css")
_LINEAR = re.compile(r"[A-Z][A-Z0-9]*-[1-9][0-9]*")
_WAITING = ("waiting-blocked", "waiting-capacity")
_UNREADABLE = ("status unreadable", "not found")


class Who(NamedTuple):
    kind: str
    text: str
    detail: str | None
    href: str | None
    bot: str | None


class Gate(NamedTuple):
    key: str
    blocker: dict | None
    who: Who
    starts: list[dict]
    then: list[dict]
    ticket: dict | None


class _Context(NamedTuple):
    you: frozenset[str]
    driver: frozenset[str]
    running: dict[str, str]
    tickets: dict[str, str | None]
    waiting: frozenset[str]
    repos: frozenset[str]
    tracked: dict[str, dict]


def ticket_key(repo: str, ticket_id: object) -> str:
    ticket_id = str(ticket_id)
    if _LINEAR.fullmatch(ticket_id):
        return ticket_id
    return f"{repo.casefold()}#{ticket_id}"


def _row_keys(row: dict) -> set[str]:
    source = row.get("source")
    ids = (row["ticket_id"], row.get("pr"), source.removeprefix("#") if source else None)
    return {ticket_key(row["repo"], ticket_id) for ticket_id in ids if ticket_id}


def _item_keys(item: dict) -> set[str]:
    return {ticket_key(item["repo"], ticket_id) for ticket_id in (item["issue"], item.get("pr")) if ticket_id}


def _blocker_key(entry: dict) -> str:
    ref = entry["ref"]
    if _LINEAR.fullmatch(ref):
        return ref
    repo, _, number = ref.rpartition("#")
    return ticket_key(repo, number)


def _context(snapshot: dict, items: list[dict]) -> _Context:
    tickets = snapshot.get("tickets") or []
    flags = [row for row in (snapshot.get("attention") or {}).get("items") or [] if row["kind"] == "needs-attention"]
    return _Context(
        you=frozenset(key for row in inbox_tickets(snapshot) for key in _row_keys(row)),
        driver=frozenset(key for row in flags for key in _row_keys(row)),
        running={key: row.get("recipient") for row in snapshot.get("running") or [] for key in _row_keys(row)},
        tickets={key: row.get("state") for row in tickets for key in _row_keys(row)},
        waiting=frozenset(key for item in items if item.get("state") in _WAITING for key in _item_keys(item)),
        repos=frozenset(
            str(row.get("repo") or "").casefold()
            for row in [*(snapshot.get("projects") or []), *items, *tickets]
        ),
        tracked={key: row for row in [*tickets, *(snapshot.get("running") or [])] for key in _row_keys(row)},
    )


_UNKNOWN = Who("unknown", "unknown", None, None, None)


def _unknown(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    return _UNKNOWN if blocker is None or blocker.get("note") in _UNREADABLE else None


def _holder(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    return Who("holder", blocker["ref"], blocker["path"], None, None) if blocker["kind"] == "file" else None


def _you(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    return Who("you", "you", None, "inbox.html", None) if key in ctx.you else None


def _driver(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    return Who("driver", "the driver", None, None, None) if key in ctx.driver else None


def _bot(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    if key not in ctx.running:
        return None
    recipient = ctx.running[key]
    return Who("bot", f"{recipient} working on it", None, None, recipient)


def _factory(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    if key in ctx.tickets:
        return Who("factory", "the factory", ctx.tickets[key], None, None)
    return Who("factory", "the factory", "its own gate", None, None) if key in ctx.waiting else None


def _nobody(ctx: _Context, key: str, blocker: dict | None) -> Who | None:
    if blocker["note"]:
        return None
    if _LINEAR.fullmatch(key) or key.rpartition("#")[0] in ctx.repos:
        return Who("nobody", "nobody yet", None, None, None)
    return None


_WHO: tuple[Callable[[_Context, str, dict | None], Who | None], ...] = (
    _unknown, _holder, _you, _driver, _bot, _factory, _nobody,
)


def _feeder_item(item: dict) -> dict:
    blocked_by = [{"path": None, "note": None, **entry} for entry in item.get("blocked_by") or []]
    return {**item, "issue": str(item["issue"]), "blocked_by": blocked_by}


def gates(snapshot: dict) -> list[Gate]:
    items = [_feeder_item(item) for item in (snapshot.get("feeder") or {}).get("items") or []]
    blocked = [item for item in items if item.get("state") == "waiting-blocked"]
    ctx = _context(snapshot, items)
    rows: dict[tuple | None, tuple[str, list[dict | None], list[dict]]] = {}
    for item in blocked:
        named: set[tuple | None] = set()
        for entry in item["blocked_by"] or [None]:
            key = _blocker_key(entry) if entry else ""
            identity = (entry["kind"], key, entry["path"]) if entry else None
            _, entries, starts = rows.setdefault(identity, (key, [], []))
            entries.append(entry)
            if identity not in named:
                named.add(identity)
                starts.append(item)

    def blocker(entries: list[dict | None]) -> dict | None:
        return min(entries, key=lambda entry: (entry["note"] not in _UNREADABLE, not entry["note"]) if entry else ())

    def then(starts: list[dict]) -> list[dict]:
        released = {key for item in starts for key in _item_keys(item)}
        return [
            item for item in blocked
            if item not in starts and any(_blocker_key(entry) in released for entry in item["blocked_by"])
        ]

    out = [
        Gate(key, entry, next(filter(None, (resolve(ctx, key, entry) for resolve in _WHO)), _UNKNOWN),
             starts, then(starts), ctx.tracked.get(key))
        for key, entries, starts in rows.values()
        for entry in [blocker(entries)]
    ]
    return sorted(out, key=lambda gate: (-len(gate.starts), gate.key))


TONE = {"you": "you", "bot": "bot", "nobody": "nobody"}
TINT = {"you": "#ff9e64", "nobody": "#f7768e", "muted": "#8b93b8"}
LEGEND = (("you", "you"), ("bot", "a bot working on it (the strip moves, in its colour)"), ("nobody", "nobody yet"))
HEADINGS = ("In the way", "Who can clear it", "Starts when it clears", "Then")
INTRO = (
    "Tickets labelled ready in GitHub or Linear that have not entered the factory. "
    "Each row is one thing in the way, who can clear it, and what starts when it clears."
)


SCRIPT = read_asset("js/backlog.js").replace("__BACKLOG__", json.dumps({
    "linear": _LINEAR.pattern, "waiting": _WAITING, "unreadable": _UNREADABLE,
    "tone": TONE, "tint": TINT, "headings": HEADINGS,
}, separators=(",", ":")).replace("<", "\\u003c"))


def _short(repo: str, number: str) -> str:
    return f"{repo.rpartition('/')[2]}#{number}"


def _ref_label(ref: str) -> str:
    return ref if _LINEAR.fullmatch(ref) else _short(*ref.rsplit("#", 1))


_WHO_TEXT: dict[str, Callable[[str], str]] = {"holder": _ref_label}


def _labels(items: list[dict]) -> list[str]:
    seen: set[str] = set()
    labels = []
    for item in items:
        repo, issue = item["repo"], item["issue"]
        if _LINEAR.fullmatch(issue):
            labels.append(issue)
        elif repo.casefold() in seen:
            labels.append(f"#{issue}")
        else:
            seen.add(repo.casefold())
            labels.append(_short(repo, issue))
    return labels


def _strip(key: str, tone: str, bot: str | None = None) -> str:
    if tone == "bot":
        return px_strip(key, effect="field", tint="bot", bot=bot, height=8)
    return px_strip(key, effect="static", tint=TINT[tone], height=8)


def gate_id(gate: Gate) -> str:
    if gate.blocker is None:
        return "none"
    return f"{gate.key} {gate.blocker['path']}" if gate.blocker["kind"] == "file" else gate.key


def _way(gate: Gate) -> str:
    blocker = gate.blocker
    if blocker is None:
        return "no blocker named"
    ref = blocker["ref"]
    if blocker["kind"] == "file":
        head = f'<b class="m">{_e(blocker["path"])}</b><span>a file another ticket is changing</span>'
    elif _LINEAR.fullmatch(ref):
        head = f'<b class="m">{_e(ref)}</b>'
    else:
        repo, number = ref.rsplit("#", 1)
        href = ticket_page_href(gate.ticket or {"repo": repo, "ticket_id": number})
        head = f'<a class="m" href="{_e(href)}">{_e(_ref_label(ref))}</a>'
    note = f'<span class="gate-note">{_e(blocker["note"])}</span>' if blocker["note"] else ""
    return head + note


def _who(gate: Gate) -> str:
    who = gate.who
    tone = TONE.get(who.kind, "muted")
    text = _e(_WHO_TEXT.get(who.kind, str)(who.text))
    detail = f" · {_e(who.detail)}" if who.detail else ""
    link = f'<a href="{_e(who.href)}">Decide it →</a>' if who.href else ""
    strip = _strip(f"gate-{gate_id(gate)}", tone, who.bot)
    return f'{strip}<span class="who-{tone}">{text}{detail}</span>{link}'


def _row(gate: Gate) -> str:
    chips = "".join(f'<span class="tk">{_e(label)}</span>' for label in _labels(gate.starts))
    then = " ".join(_e(label) for label in _labels(gate.then))
    return (
        f'<li class="gate" data-gate="{_e(gate_id(gate))}">'
        f'<div class="gate-way">{_way(gate)}</div>'
        f'<div class="gate-who">{_who(gate)}</div>'
        f'<div class="gate-starts"><b class="gate-n">{len(gate.starts)}</b>{chips}</div>'
        f'<div class="gate-then">{then}</div></li>'
    )


def _legend() -> str:
    tones = "".join(f'<span class="legend-{tone}">{_strip(f"legend-{tone}", tone)}{_e(label)}</span>'
                    for tone, label in LEGEND)
    return f'<p class="gate-legend"><span class="lab">who can clear it</span>{tones}</p>'


def _gates(rows: list[Gate]) -> str:
    if not rows:
        return '<p class="empty">Nothing is waiting behind a gate.</p>'
    heads = "".join(f'<span class="lab">{_e(head)}</span>' for head in HEADINGS)
    return f'<div class="gate-head">{heads}</div><ul class="gates">{"".join(map(_row, rows))}</ul>'


def backlog_main(snapshot: dict) -> str:
    inner = (
        '<p class="sub">most tickets released first</p>' + _legend()
        + f'<div id="bl-gates-body">{_gates(gates(snapshot))}</div>'
    )
    return (
        '<div id="backlog"><nav aria-label="Breadcrumb"><a href="tickets.html">Tickets</a> / Backlog</nav>'
        f'<h1>Backlog</h1><p class="intro">{INTRO}</p>{_panel("bl-gates", "Gates", inner)}</div>'
    )
