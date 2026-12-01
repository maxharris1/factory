from __future__ import annotations

from typing import NamedTuple

from lib.dashboard_pages.common import _e, _panel, _span, _ticket, duration, ticket_page_href
from lib.dashboard_pages.tickets import JOB_CHIPS, WAITING, _EMPTY, _key, board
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


class TicketsColumn(NamedTuple):
    phase: str
    name: str
    count: int
    shown: tuple[TicketsCard, ...]
    more: tuple[TicketsCard, ...]
    empty: str


class TicketsView(NamedTuple):
    available: bool
    open: int
    columns: tuple[TicketsColumn, ...]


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
    return TicketsView(available=found["available"], open=found["open"], columns=columns)


def _card_html(card: TicketsCard) -> str:
    age_html = (
        _span("mc-tk-age", f"{card.age_prefix}{duration(card.age_seconds)}")
        if card.age_seconds is not None else ""
    )
    return (
        f'<div class="mc-tk-item" data-card="{_e(card.key)}">'
        f'<a class="mc-tk-card mc-tk-{_e(card.tone)}" href="{_e(card.href)}" data-ticket="{_e(card.key)}">'
        f'<span class="mc-tk-id">{_e(card.label)}</span>'
        f'<span class="mc-tk-meta"><span class="mc-tk-status">{_e(card.status)}</span>{age_html}</span></a></div>'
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


def render_main(snapshot: dict) -> str:
    view = view_model(snapshot)
    if not view.available:
        inner = '<p class="empty">statechart unavailable</p>'
    else:
        inner = f'<div class="mc-tk-board" data-pane="board">{"".join(_column_html(col) for col in view.columns)}</div>'
    body = f'<div class="mc-tk-body" id="mc-tk-body" data-view="board">{inner}</div>'
    return _panel(
        "mc-tk-open",
        "Open tickets",
        body,
        count=f"{view.open} open" if view.available else "",
        extra="mc-tk-panel",
        count_id="mc-tk-count",
    )
