"""The Backlog gate model (#2442) and page (#2494, #2445): counters, project filter, gates, Can start now, and Fed today.

Who can clear a gate follows SPEC section 7, one resolver per row of its table.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime
from typing import Callable, NamedTuple

from lib.dashboard_pages.common import _e, _num, _panel, duration, px_strip, ticket_page_href
from lib.dashboard_pages.slots import lane_devices
from lib.dashboard_static import read_asset

CSS = read_asset("css/backlog.css")
GATE_LIMIT = 10
FED_LIMIT = 4
_FED = ("fed", "done")
_LINEAR = re.compile(r"[A-Z][A-Z0-9]*-[1-9][0-9]*")
FEEDER_WAITING = ("waiting-blocked", "waiting-capacity")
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


class Counters(NamedTuple):
    ready: int | None
    fed: int | None
    gated: int | None
    can_start: int | None
    idle: int


class Hidden(NamedTuple):
    tickets: int
    blockers: int
    files: int


class ProjectOption(NamedTuple):
    repo: str
    label: str


class Backlog(NamedTuple):
    has_feeder: bool
    project: str
    projects: list[ProjectOption]
    counters: Counters
    line: str
    gates: list[Gate]
    shown: list[Gate]
    hidden: Hidden
    start_now: list[dict]
    fed: list[dict]
    fed_shown: list[dict]
    fed_more: int
    tracked: dict[str, dict]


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


def _waits_on_you_rows(snapshot: dict) -> list[dict]:
    rows: list[dict] = []
    for row in snapshot.get("tickets") or ():
        if not isinstance(row, dict):
            continue
        wait = row.get("wait")
        why = wait.get("why") if isinstance(wait, dict) else None
        if row.get("state") in ("waiting-max", "awaiting-ok") or why in ("awaiting-ok", "visual-qa-review"):
            rows.append(row)
    return rows


def _context(snapshot: dict, items: list[dict]) -> _Context:
    tickets = snapshot.get("tickets") or []
    flags = [row for row in (snapshot.get("attention") or {}).get("items") or [] if row["kind"] == "needs-attention"]
    return _Context(
        you=frozenset(key for row in _waits_on_you_rows(snapshot) for key in _row_keys(row)),
        driver=frozenset(key for row in flags for key in _row_keys(row)),
        running={key: row.get("recipient") for row in snapshot.get("running") or [] for key in _row_keys(row)},
        tickets={key: row.get("state") for row in tickets for key in _row_keys(row)},
        waiting=frozenset(key for item in items if item.get("state") in FEEDER_WAITING for key in _item_keys(item)),
        repos=frozenset(
            str(row.get("repo") or "").casefold()
            for row in [*(snapshot.get("projects") or []), *items, *tickets]
        ),
        tracked={
            key: row
            for row in [*tickets, *(snapshot.get("queued") or []), *(snapshot.get("running") or [])]
            for key in _row_keys(row)
        },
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


def _build_gates(blocked: list[dict], ctx: _Context) -> list[Gate]:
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


def gates(snapshot: dict) -> list[Gate]:
    items = [_feeder_item(item) for item in (snapshot.get("feeder") or {}).get("items") or []]
    blocked = [item for item in items if item.get("state") == "waiting-blocked"]
    return _build_gates(blocked, _context(snapshot, items))


def _short_repo(repo: str) -> str:
    return repo.rpartition("/")[2]


def _projects(items: list[dict]) -> list[ProjectOption]:
    counts: dict[str, int] = {}
    first: dict[str, str] = {}
    for item in items:
        repo = str(item.get("repo") or "")
        if not repo:
            continue
        key = repo.casefold()
        counts[key] = counts.get(key, 0) + 1
        first.setdefault(key, repo)
    ordered = sorted(first.items(), key=lambda pair: (-counts[pair[0]], _short_repo(pair[1]).casefold(), pair[0]))
    short_counts: dict[str, int] = {}
    for _, repo in ordered:
        skey = _short_repo(repo).casefold()
        short_counts[skey] = short_counts.get(skey, 0) + 1
    return [
        ProjectOption(repo, repo if short_counts[_short_repo(repo).casefold()] > 1 else _short_repo(repo))
        for _, repo in ordered
    ]


def _idle_slots(snapshot: dict) -> int:
    slots = snapshot.get("slots")
    if not slots:
        return 0
    draining = {row["name"] for row in slots.get("devices") or [] if row.get("drain")}
    devices, _ = lane_devices({"running": [], **snapshot})
    return sum(
        max(0, dev["slot_max"] - dev["used"])
        for dev in devices
        if dev["enabled"] and not dev["placeholder"] and dev["slot_max"] and dev["name"] not in draining
    )


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _since_midnight(snapshot: dict) -> float:
    now = snapshot.get("generated_at_epoch")
    if _is_number(now):
        dt = datetime.fromtimestamp(now)
        midnight = dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return now - midnight
    return 86400.0


def _plural(count: int, word: str) -> str:
    return f"{_num(count)} {word if count == 1 else word + 's'}"


def _summary_line(has_feeder: bool, counters: Counters, all_gates: list[Gate]) -> str:
    if not has_feeder:
        return "No feeder snapshot yet."
    can_start, gated, idle = counters.can_start or 0, counters.gated or 0, counters.idle
    if can_start == 0 and gated == 0:
        first = "Nothing is waiting in the backlog."
    elif can_start == 0:
        first = (
            "Nothing can start, and capacity is not why."
            if idle > 0
            else "Nothing can start, and no slots are idle."
        )
    elif idle > 0:
        first = f"{_plural(can_start, 'ticket')} can start now, with {_plural(idle, 'slot')} idle."
    else:
        first = f"{_plural(can_start, 'ticket')} can start as soon as a slot opens."
    you_gates = [gate for gate in all_gates if gate.who.kind == "you"]
    if not you_gates:
        return first
    other_tickets = {
        (item["repo"].casefold(), item["issue"])
        for gate in all_gates
        if gate.who.kind != "you"
        for item in gate.starts
    }
    released = {
        (item["repo"].casefold(), item["issue"])
        for gate in you_gates
        for item in gate.starts
    } - other_tickets
    if not released:
        return first
    releasing_gates = [
        gate for gate in you_gates
        if any((item["repo"].casefold(), item["issue"]) in released for item in gate.starts)
    ]
    decisions = "the decision" if len(releasing_gates) == 1 else f"the {_num(len(releasing_gates))} decisions"
    return f"{first} Clearing {decisions} in your inbox releases {_plural(len(released), 'ticket')}."


def backlog_model(snapshot: dict, *, project: str = "", show_all: bool = False) -> Backlog:
    feeder = snapshot.get("feeder")
    has_feeder = feeder is not None
    all_items = [_feeder_item(item) for item in (feeder or {}).get("items") or []]
    projects = _projects(all_items)
    matched = next((opt.repo for opt in projects if opt.repo.casefold() == project.casefold()), "") if project else ""
    scoped = [item for item in all_items if item["repo"].casefold() == matched.casefold()] if matched else all_items

    idle = _idle_slots(snapshot)
    if has_feeder:
        counters = Counters(
            ready=len(scoped),
            fed=sum(1 for item in scoped if item.get("state") in _FED),
            gated=sum(1 for item in scoped if item.get("state") == "waiting-blocked"),
            can_start=sum(1 for item in scoped if item.get("state") == "waiting-capacity"),
            idle=idle,
        )
    else:
        counters = Counters(None, None, None, None, idle)

    ctx = _context(snapshot, all_items)
    blocked = [item for item in scoped if item.get("state") == "waiting-blocked"]
    all_gates = _build_gates(blocked, ctx)
    shown = all_gates if show_all else all_gates[:GATE_LIMIT]
    rest = all_gates[len(shown):]
    shown_items = {(item["repo"].casefold(), item["issue"]) for gate in shown for item in gate.starts}
    hidden_items = {(item["repo"].casefold(), item["issue"]) for gate in rest for item in gate.starts} - shown_items
    hidden = Hidden(
        tickets=len(hidden_items),
        blockers=len(rest),
        files=sum(1 for gate in rest if gate.blocker and gate.blocker["kind"] == "file"),
    )

    start_now = [item for item in scoped if item.get("state") == "waiting-capacity"]
    since_midnight = _since_midnight(snapshot)
    fed = sorted(
        [
            item for item in scoped
            if item.get("state") not in FEEDER_WAITING
            and _is_number(item.get("fed_age_seconds"))
            and 0 <= item["fed_age_seconds"] <= since_midnight
        ],
        key=lambda item: (item["fed_age_seconds"], item["repo"].casefold(), item["issue"]),
    )
    fed_shown = fed[:FED_LIMIT]
    fed_more = max(0, len(fed) - FED_LIMIT)
    line = _summary_line(has_feeder, counters, all_gates)
    return Backlog(
        has_feeder=has_feeder, project=matched, projects=projects, counters=counters, line=line,
        gates=all_gates, shown=shown, hidden=hidden, start_now=start_now, fed=fed,
        fed_shown=fed_shown, fed_more=fed_more, tracked=ctx.tracked,
    )


TONE = {"you": "you", "bot": "bot", "nobody": "nobody"}
TINT = {"you": "#ff9e64", "nobody": "#f7768e", "muted": "#8b93b8"}
LEGEND = (("you", "you"), ("bot", "a bot working on it (the strip moves, in its colour)"), ("nobody", "nobody yet"))
HEADINGS = ("In the way", "Who can clear it", "Starts when it clears", "Then")
INTRO = (
    "Tickets labelled ready in GitHub or Linear that have not entered the factory. "
    "Each row is one thing in the way, who can clear it, and what starts when it clears."
)


SCRIPT = read_asset("js/backlog.js").replace("__BACKLOG__", json.dumps({
    "gate_limit": GATE_LIMIT, "fed_limit": FED_LIMIT, "fed_states": _FED,
    "linear": _LINEAR.pattern, "waiting": FEEDER_WAITING, "unreadable": _UNREADABLE,
    "tone": TONE, "tint": TINT, "headings": HEADINGS,
}, separators=(",", ":")).replace("<", "\\u003c"))


def _short(repo: str, number: str) -> str:
    return f"{repo.rpartition('/')[2]}#{number}"


def _ref_label(ref: str) -> str:
    return ref if _LINEAR.fullmatch(ref) else _short(*ref.rsplit("#", 1))


def _item_label(item: dict) -> str:
    issue = item["issue"]
    return issue if _LINEAR.fullmatch(issue) else _short(item["repo"], issue)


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


def _hidden_text(hidden: Hidden) -> str:
    blockers = "1 other blocker" if hidden.blockers == 1 else f"{_num(hidden.blockers)} other blockers"
    if hidden.tickets > 0:
        tickets = "1 more ticket waits" if hidden.tickets == 1 else f"{_num(hidden.tickets)} more tickets wait"
        text = f"{tickets}, spread over {blockers}."
    else:
        text = f"{blockers} not shown."
    if hidden.files > 0:
        text += " Some wait on a file another ticket is changing, not on a dependency."
    return text


def _gates(rows: list[Gate], hidden: Hidden) -> str:
    if not rows:
        return '<p class="empty">Nothing is waiting behind a gate.</p>'
    heads = "".join(f'<span class="lab">{_e(head)}</span>' for head in HEADINGS)
    more = (
        f'<div class="gate-more"><span>{_e(_hidden_text(hidden))}</span>'
        '<button class="bl-btn" type="button" data-action="show-all">Show all gates</button></div>'
        if hidden.blockers > 0 else ""
    )
    return f'<div class="gate-head">{heads}</div><ul class="gates">{"".join(map(_row, rows))}</ul>{more}'


def _counter_cell(key: str, value: int | None, label: str, *, warn: bool = False) -> str:
    cell_cls = "bl-cell bl-cell-warn" if warn and value else "bl-cell"
    num_cls = "bl-n bl-n-zero" if not value else "bl-n"
    return (
        f'<div class="{cell_cls}" data-counter="{key}">'
        f'<span class="{num_cls}">{_num(value)}</span><span class="bl-lbl">{_e(label)}</span></div>'
    )


def _counters(model: Backlog) -> str:
    project_label = next((opt.label for opt in model.projects if opt.repo == model.project), "")
    ready_label = f"labelled ready in {project_label}" if project_label else "labelled ready, all projects"
    c = model.counters
    cells = "".join((
        _counter_cell("ready", c.ready, ready_label),
        _counter_cell("fed", c.fed, "already fed into the factory"),
        _counter_cell("gated", c.gated, "waiting behind a gate", warn=True),
        _counter_cell("can_start", c.can_start, "can start right now"),
        _counter_cell("idle", c.idle, "slots idle to take them"),
    ))
    return f'{cells}<div class="bl-cell bl-cell-summary"><span class="bl-line">{_e(model.line)}</span></div>'


def _filter_button(repo: str, label: str, active: bool) -> str:
    pressed = "true" if active else "false"
    return f'<button class="bl-btn" type="button" data-project="{_e(repo)}" aria-pressed="{pressed}">{_e(label)}</button>'


def _filters(model: Backlog) -> str:
    buttons = [_filter_button("", "all", not model.project)]
    buttons += [_filter_button(opt.repo, opt.label, opt.repo == model.project) for opt in model.projects]
    return "".join(buttons)


def _tier_text(item: dict) -> str | None:
    tier = item.get("tier")
    if tier is None:
        return None
    own = item.get("own_tier")
    return f"tier {tier}" + ("" if own == tier else f" (own {'none' if own is None else own})")


def _start_now(items: list[dict]) -> str:
    if not items:
        return (
            '<p class="empty">No ticket is free of a gate. '
            "When one is, it shows here with its tier and the slot it is waiting for.</p>"
        )
    rows = []
    for item in items:
        title = f'<span class="bl-title">{_e(item["title"])}</span>' if item.get("title") else ""
        tier_text = _tier_text(item)
        tier = f'<span class="bl-tier">{_e(tier_text)}</span>' if tier_text else ""
        reason = f'<span class="bl-reason">{_e(item["reason"])}</span>' if item.get("reason") else ""
        rows.append(f'<li class="bl-row"><b class="m">{_e(_item_label(item))}</b>{title}{tier}{reason}</li>')
    return f'<ul class="bl-list">{"".join(rows)}</ul>'


def _fed_href(item: dict, tracked: dict[str, dict]) -> str | None:
    for key in (ticket_key(item["repo"], tid) for tid in (item["issue"], item.get("pr")) if tid):
        if key in tracked:
            return ticket_page_href(tracked[key])
    return None


def _fed_today(items: list[dict], more: int, tracked: dict[str, dict]) -> str:
    if not items:
        return '<p class="empty">Nothing fed today.</p>'
    rows = []
    for item in items:
        title = f'<span class="bl-title">{_e(item["title"])}</span>' if item.get("title") else ""
        pr = f'<span class="bl-pr">→ PR #{_e(item["pr"])}</span>' if item.get("pr") else ""
        age = f'<span class="bl-age">{_e(duration(item["fed_age_seconds"]))} ago</span>'
        inner = f'<b class="m">{_e(_item_label(item))}</b>{title}{pr}{age}'
        href = _fed_href(item, tracked)
        row = f'<a class="bl-row" href="{_e(href)}">{inner}</a>' if href else f'<div class="bl-row">{inner}</div>'
        rows.append(f"<li>{row}</li>")
    tail = f'<p class="bl-more">{_num(more)} more today</p>' if more > 0 else ""
    return f'<ul class="bl-list">{"".join(rows)}</ul>{tail}'


def backlog_main(snapshot: dict, *, project: str = "", show_all: bool = False) -> str:
    model = backlog_model(snapshot, project=project, show_all=show_all)
    gates_inner = (
        f'<div class="gate-tools"><div class="bl-filters" id="bl-filters" role="group" aria-label="Project">'
        f'{_filters(model)}</div>{_legend()}</div>'
        f'<div id="bl-gates-body">{_gates(model.shown, model.hidden)}</div>'
    )
    gates_panel = _panel("bl-gates", "Gates", gates_inner, count="most tickets released first")
    start_panel = _panel(
        "bl-start", "Can start now",
        '<p class="bl-explain">Run this next… applies the urgent label. '
        'It reorders tickets that can start and does not lift a gate.</p>'
        f'<div id="bl-start-body">{_start_now(model.start_now)}</div>',
        count=f"{_num(len(model.start_now))} · in the order the feeder will take them",
        count_id="bl-start-count", extra="" if model.start_now else "bl-empty",
    )
    fed_panel = _panel(
        "bl-fed", "Fed today", f'<div id="bl-fed-body">{_fed_today(model.fed_shown, model.fed_more, model.tracked)}</div>',
        count=f"{_num(len(model.fed))} · most recent first",
        count_id="bl-fed-count", extra="" if model.fed else "bl-empty",
    )
    return (
        '<div id="backlog">'
        '<div class="bl-head"><nav aria-label="Breadcrumb"><a href="tickets.html">Tickets</a> / Backlog</nav>'
        f'<h1>Backlog</h1><p class="intro">{INTRO}</p></div>'
        f'<div class="bl-counters" id="bl-counters">{_counters(model)}</div>'
        f'{gates_panel}'
        f'<div class="bl-bottom">{start_panel}{fed_panel}</div>'
        "</div>"
    )
