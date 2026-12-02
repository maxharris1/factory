from __future__ import annotations

from typing import NamedTuple

from lib.dashboard_pages.backlog import FEEDER_WAITING
from lib.dashboard_pages.common import _e, _num, _panel, _short, _span, _ticket, duration, ticket_page_href
from lib.dashboard_pages.shell import px_job_strip, px_strip
from lib.dashboard_pages.tickets import _WAIT_TINT, JOB_CHIPS, WAITING, _EMPTY, _key, board
from lib.dashboard_static import read_asset

CSS = read_asset("css/tickets2.css")
SCRIPT = read_asset("js/tickets2.js")


class TicketsCard(NamedTuple):
    key: str
    label: str
    href: str
    status: str
    age_prefix: str
    age_seconds: int | None
    tone: str
    strip: str


class TicketsColumn(NamedTuple):
    phase: str
    name: str
    count: int
    shown: tuple[TicketsCard, ...]
    more: tuple[TicketsCard, ...]
    empty: str


class StateCounts(NamedTuple):
    backlog: int
    open: int
    shipped: int
    stopped: int


class TicketsView(NamedTuple):
    available: bool
    open: int
    columns: tuple[TicketsColumn, ...]
    total: int
    projects: tuple[tuple[str, int], ...]
    counts: StateCounts


def _live_status(ticket: dict, live: dict) -> tuple[str, str]:
    state = live.get("stale_cause") or live.get("job_state")
    chip = JOB_CHIPS.get(state) if isinstance(state, str) else None
    if chip is not None:
        text, tone = chip[0], chip[1]
        if live.get("overdue") and tone != "bad":
            return (f"{live['recipient']} · {text} · overdue", "bad")
        return (f"{live['recipient']} · {text}", tone)
    if live.get("overdue"):
        return (f"{live['recipient']} · overdue", "bad")
    if live.get("job_state") == "running":
        return (f"{live['recipient']} · {ticket['state']}", "live")
    label = str(state) if state else ticket["state"]
    return (f"{live['recipient']} · {label}", "muted")


def _strip(card: dict) -> str:
    ticket, live = card["ticket"], card["live"]
    key = f"mc-tk-{_key(ticket)}"
    if card["phase"] == "Stop":
        return px_strip(key, state="stuck", height=8)
    if ticket["state"] in WAITING or (ticket.get("ci_wait") and not (live or card["queued"])):
        return px_strip(key, effect="static", tint=_WAIT_TINT, height=8)
    if card["kind"] == "queued":
        return px_strip(key, effect="conveyor", tint="bot", bot=card["queued"]["recipient"], still=True, height=8)
    if live:
        return px_job_strip(live, height=8)
    return px_strip(key, state="unknown", height=8)


def _card_model(card: dict) -> TicketsCard:
    ticket, live, queued, kind = card["ticket"], card["live"], card["queued"], card["kind"]
    if card["phase"] == "Stop":
        status, tone, age_prefix, age_seconds = (
            "stuck" if ticket["stuck"] else ticket["state"], "bad", "", ticket.get("state_age_seconds"),
        )
    elif live:
        status, tone = _live_status(ticket, live)
        age_prefix, age_seconds = "T+ ", live.get("elapsed_seconds")
    elif kind == "queued":
        status, tone, age_prefix, age_seconds = (
            f"queued · {queued['recipient']}", "muted", "waiting ", queued.get("age_seconds"),
        )
    elif ticket["state"] in WAITING:
        status, tone, age_prefix, age_seconds = ("on you", "warn", "", ticket.get("state_age_seconds"))
    elif ticket.get("ci_wait"):
        status, tone, age_prefix, age_seconds = ("waiting on CI", "warn", "", ticket["ci_wait"].get("waiting_seconds"))
    else:
        status, tone, age_prefix, age_seconds = (ticket["state"], "muted", "", ticket.get("state_age_seconds"))
    return TicketsCard(
        key=_key(ticket),
        label=_ticket(ticket),
        href=ticket_page_href(ticket),
        status=status,
        age_prefix=age_prefix,
        age_seconds=age_seconds,
        tone=tone,
        strip=_strip(card),
    )


def view_model(snapshot: dict, project: str | None = None) -> TicketsView:
    found = board(snapshot, project)
    columns = tuple(
        TicketsColumn(
            phase=col["phase"],
            name=col["name"],
            count=len(col["cards"]),
            shown=tuple(_card_model(card) for card in col["shown"]),
            more=tuple(_card_model(card) for card in col["more"]),
            empty=_EMPTY.get(col["phase"], f"nothing in {col['phase'].lower()}"),
        )
        for col in found["columns"]
    )
    waiting = [
        item for item in (snapshot.get("feeder") or {}).get("items") or ()
        if item.get("state") in FEEDER_WAITING and project in (None, item.get("repo"))
    ]
    counts = StateCounts(
        backlog=len(waiting),
        open=found["open"],
        shipped=found["shipped"],
        stopped=sum(col.count for col in columns if col.phase == "Stop"),
    )
    return TicketsView(
        available=found["available"],
        open=found["open"],
        columns=columns,
        total=found["total"],
        projects=tuple(found["projects"]),
        counts=counts,
    )


VIEWS = (("board", "Board"), ("table", "Table"))
NO_ROWS = '<tr><td class="mc-tk-empty" colspan="4">no open tickets</td></tr>'


def _age_html(card: TicketsCard) -> str:
    if card.age_seconds is None:
        return ""
    return _span("mc-tk-age", f"{card.age_prefix}{duration(card.age_seconds)}")


def _card_html(card: TicketsCard) -> str:
    return (
        f'<div class="mc-tk-item" data-card="{_e(card.key)}">'
        f'<a class="mc-tk-card mc-tk-{_e(card.tone)}" href="{_e(card.href)}" data-ticket="{_e(card.key)}">'
        f'<span class="mc-tk-strip" aria-hidden="true">{card.strip}</span>'
        f'<span class="mc-tk-id">{_e(card.label)}</span>'
        f'<span class="mc-tk-meta"><span class="mc-tk-status">{_e(card.status)}</span>{_age_html(card)}</span></a></div>'
    )


def _column_html(col: TicketsColumn) -> str:
    count_cls = "mc-tk-count mc-tk-stopped" if col.phase == "Stop" and col.count else "mc-tk-count"
    cards = "".join(_card_html(card) for card in col.shown) or f'<div class="mc-tk-empty">{_e(col.empty)}</div>'
    more = ""
    if col.more:
        more_cards = "".join(_card_html(card) for card in col.more)
        more = (
            f'<details class="mc-tk-more" data-more="{_e(col.phase)}">'
            f"<summary>+{len(col.more)} more</summary>"
            f'<div class="mc-tk-more-list">{more_cards}</div></details>'
        )
    return (
        f'<div class="mc-tk-col" data-phase="{_e(col.phase)}">'
        f'<div class="mc-tk-head"><span class="mc-tk-name">{_e(col.name)}</span>'
        f'<span class="{count_cls}">{col.count}</span></div>{cards}{more}</div>'
    )


def _row_html(col: TicketsColumn, card: TicketsCard) -> str:
    return (
        f'<tr class="mc-tk-row mc-tk-{_e(card.tone)}" data-row="{_e(card.key)}">'
        f'<td><a class="mc-tk-link" href="{_e(card.href)}" data-ticket="{_e(card.key)}">{_e(card.label)}</a></td>'
        f'<td>{_e(col.name)}</td><td class="mc-tk-status">{_e(card.status)}</td><td>{_age_html(card)}</td></tr>'
    )


def _table_html(view: TicketsView) -> str:
    rows = "".join(_row_html(col, card) for col in view.columns for card in (*col.shown, *col.more))
    head = "".join(f'<th scope="col">{name}</th>' for name in ("Ticket", "Phase", "Status", "Age"))
    return (
        f'<table class="mc-tk-table" data-pane="table"><thead><tr>{head}</tr></thead>'
        f"<tbody>{rows or NO_ROWS}</tbody></table>"
    )


def _views_html() -> str:
    buttons = "".join(
        f'<button class="mc-tk-view" type="button" data-tk-view="{view}" '
        f'aria-pressed="{"true" if view == "board" else "false"}">{label}</button>'
        for view, label in VIEWS
    )
    return f'<div class="mc-tk-views" id="mc-tk-views" role="group" aria-label="View">{buttons}</div>'


SEARCH_HINT = "a ticket id, a PR number, or words from the title"
STATES = ("open", "shipped", "stopped")


def _project_button(text: str, repo: str) -> str:
    return (
        f'<button class="mc-tk-btn" type="button" data-tk-project="{_e(repo)}" '
        f'aria-pressed="{"false" if repo else "true"}">{_e(text)}</button>'
    )


def _projects_html(view: TicketsView) -> str:
    buttons = _project_button(f"all {_num(view.total)}", "") + "".join(
        _project_button(f"{_short(repo)} {_num(count)}", repo) for repo, count in view.projects
    )
    return f'<div class="mc-tk-projects" id="mc-tk-projects" role="group" aria-label="Project">{buttons}</div>'


def _states_html(counts: StateCounts) -> str:
    states = "".join(
        f'<span class="mc-tk-btn{" mc-tk-on" if name == "open" else ""}" data-tk-state="{name}">'
        f"{name} {_num(getattr(counts, name))}</span>"
        for name in STATES
    )
    return (
        f'<div class="mc-tk-states" id="mc-tk-states" role="group" aria-label="State">'
        f'<a class="mc-tk-btn" href="backlog.html" data-tk-state="backlog">backlog {_num(counts.backlog)}</a>'
        f"{states}</div>"
    )


def _filters_html(view: TicketsView) -> str:
    return (
        '<div class="mc-tk-filters">'
        '<label class="mc-tk-find"><span class="mc-tk-find-label">Find any ticket</span>'
        f'<input class="mc-tk-search" id="mc-tk-search" type="search" placeholder="{SEARCH_HINT}" '
        'autocomplete="off" spellcheck="false"></label>'
        f"{_projects_html(view)}{_states_html(view.counts)}</div>"
    )


def render_main(snapshot: dict) -> str:
    view = view_model(snapshot)
    if not view.available:
        inner = '<p class="empty">statechart unavailable</p>'
    else:
        board_html = "".join(_column_html(col) for col in view.columns)
        inner = f'<div class="mc-tk-board" data-pane="board">{board_html}</div>{_table_html(view)}'
    body = f'{_views_html()}<div class="mc-tk-body" id="mc-tk-body" data-view="board">{inner}</div>'
    return _filters_html(view) + _panel(
        "mc-tk-open",
        "Open tickets",
        body,
        count=f"{view.open} open" if view.available else "",
        extra="mc-tk-panel",
        count_id="mc-tk-count",
    )
