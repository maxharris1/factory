from __future__ import annotations

from lib.dashboard_pages.common import _chip, _e, _panel, _span, _when
from lib.dashboard_static import read_asset

CSS = read_asset("css/routing_editor.css")

TITLE = "Routing shares"
ROLES = ("build", "review")
DIFFICULTY = {"hard": "prefer hard", "any": "any", "easy": "prefer easy"}
SEATS = {"on": ("on", "ok"), "off": ("off", "muted"), "na": ("not available", "muted")}
FLAGS = {"unmentioned": "not in the saved override", "unlisted": "no longer in routing.yml"}
STATES = {
    "missing": "config/routing.yml not found",
    "invalid": "config/routing.yml is invalid; Role routing lists the errors",
}
NO_MODEL = "harness default"
LIST_ORDER = "list order"
REST = "rest by list order"
NOTES = (
    "A fix or a re-build follows the build route stored on its ticket, not these shares.",
    "A plan runs on the harness that builds its ticket.",
    "Only a repo whose factory.md has a routing: block uses these shares.",
    "A change applies to the next ticket routed for the first time; a ticket already routed keeps its route.",
    "The guards and the cross-family review rule still apply to whichever harness is drawn.",
)


def _kind(seat: dict) -> str:
    return "on" if seat["on"] else "off" if seat["listed"] else "na"


def _share(share: int) -> str:
    return _span("re-share", f"{share}%")


def _seat(role: str, seat: dict) -> str:
    kind = _kind(seat)
    word, tone = SEATS[kind]
    model = _span("re-model", seat["model"] or NO_MODEL) if seat["listed"] else ""
    share = {"on": _span("muted", LIST_ORDER)}.get(kind, "") if seat["share"] is None else _share(seat["share"])
    flag = "" if seat["flag"] is None else _chip(FLAGS[seat["flag"]], "warn")
    return f'<td class="re-seat {kind}" data-role="{role}">{model}{_chip(word, tone)}{share}{flag}</td>'


def _row(row: dict) -> str:
    harness = _e(row["harness"])
    seats = "".join(_seat(role, row[role]) for role in ROLES)
    difficulty = DIFFICULTY[row["difficulty"]]
    return f'<tr data-harness="{harness}"><th scope="row">{harness}</th>{seats}<td class="re-diff">{difficulty}</td></tr>'


def _total(role: str, rows: list[dict], saved: bool) -> str:
    total = sum(row[role]["share"] or 0 for row in rows if row[role]["on"])
    cls = "re-total warn" if saved and total != 100 else "re-total"
    rest = "" if saved else _span("muted", REST)
    return f'<td class="{cls}" data-role="{role}">{_share(total)}{rest}</td>'


def _table(editor: dict) -> str:
    rows = editor["rows"]
    saved = editor["version"] is not None
    head = "".join(f"<th>{name}</th>" for name in ("harness", *ROLES, "difficulty"))
    body = "".join(_row(row) for row in rows)
    totals = "".join(_total(role, rows, saved) for role in ROLES)
    return (
        f'<div class="re-scroll"><table class="re-table"><thead><tr>{head}</tr></thead><tbody>{body}</tbody>'
        f'<tfoot><tr><th scope="row">total</th>{totals}<td></td></tr></tfoot></table></div>'
    )


def _source(editor: dict, now: float) -> str:
    version, saved_by, saved_at = editor["version"], editor["saved_by"], editor["saved_at"]
    if version is None:
        return f'<p class="re-source">{_chip("tracked defaults")}</p>'
    when = _span("when", None) if saved_at is None else _when(now - saved_at, suffix=" ago")
    return f'<p class="re-source">{_chip(f"saved version {version}", "ok")}{_span("re-by", "by " + saved_by)}{when}</p>'


def _routing_editor(snapshot: dict) -> str:
    editor = snapshot["routing_editor"]
    state = editor["state"]
    body = _table(editor) if state == "ok" else f'<p class="empty">{STATES[state]}</p>'
    notes = "".join(f"<li>{_e(note)}</li>" for note in NOTES)
    inner = f'{_source(editor, snapshot["generated_at_epoch"])}{body}<ul class="re-notes">{notes}</ul>'
    return _panel("routing-editor", TITLE, inner)
