from __future__ import annotations

import json

from lib.dashboard_pages.common import _b, _chip, _e, _feed, _panel, _span, _when, duration
from lib.dashboard_pages.settings import READ_ONLY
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
SUB = "Recent changes"
NO_CHANGES = "No change has been saved or refused yet"
TONES = {"applied": "ok", "refused": "bad"}
REASONS = {
    "bad-shape": "the change was not a set of harness settings",
    "unknown-role": "a harness setting names something other than build, review or difficulty",
    "unknown-difficulty": "a difficulty is not hard, any or easy",
    "bad-share": "a share is not a whole number from 0 to 100",
    "unknown-harness": "a harness is unknown or has no seat for a role it was given",
    "empty-pool": "a routing pool would have no harness on",
    "build-total": "the build shares do not total 100",
    "review-total": "the review shares do not total 100",
    "no-cross-family-reviewer": "a builder would have no reviewer from another model family",
    "changed": "another change was saved first",
}
LIVE = {
    "TITLE": "live distribution",
    "TONES": {"ok": "ok", "missing": "muted", "invalid": "warn", "stale": "warn"},
    "WINDOW": "window ",
    "COMPUTED": "computed ",
    "HEAD": ("harness", "target", "model", "tickets", "risk-high", "plan-first"),
    "COUNTS": ("tickets", "risk_high", "plan_first"),
    "IDLE": "no data: no ticket ran in the window",
    "STATES": {
        "missing": "no data: the live numbers have not been computed yet",
        "invalid": "no data: the stored live numbers could not be read",
        "stale": "no data: the live numbers are stale",
    },
}
SCRIPT = read_asset("js/routing_editor.js").replace("__ROUTING_EDITOR__", json.dumps(
    {
        "TITLE": TITLE, "ROLES": ROLES, "DIFFICULTY": DIFFICULTY, "SEATS": SEATS, "FLAGS": FLAGS, "STATES": STATES,
        "NO_MODEL": NO_MODEL, "LIST_ORDER": LIST_ORDER, "REST": REST, "NOTES": NOTES, "SUB": SUB,
        "NO_CHANGES": NO_CHANGES, "TONES": TONES, "REASONS": REASONS, "READ_ONLY": READ_ONLY, "LIVE": LIVE,
    },
    separators=(",", ":"),
))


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


def _ago(at: float | None, now: float) -> str:
    return _span("when", None) if at is None else _when(now - at, suffix=" ago")


def _source(editor: dict, now: float) -> str:
    version, saved_by = editor["version"], editor["saved_by"]
    if version is None:
        return f'<p class="re-source">{_chip("tracked defaults")}</p>'
    by = _span("re-by", "by " + saved_by)
    return f'<p class="re-source">{_chip(f"saved version {version}", "ok")}{by}{_ago(editor["saved_at"], now)}</p>'


def _change(change: dict, now: float) -> str:
    error = change["error"]
    what = f'{change["previous"]} → {change["new"]}' if error is None else REASONS.get(error, error)
    row_id = _span("re-id", f"#{change['id']}")
    return (
        f'{row_id}{_b(change["actor"])}{_span(None, change["action"])}'
        f'{_chip(change["result"], TONES.get(change["result"], "muted"))}{_span("what", what)}{_ago(change["at"], now)}'
    )


def _live_role(role: str, counts: dict) -> str:
    if counts["tickets"]:
        cells = "".join(f"<td>{counts[key]}</td>" for key in LIVE["COUNTS"])
    else:
        cells = f'<td colspan="3">{LIVE["IDLE"]}</td>'
    head = f'<th scope="rowgroup" colspan="3">{role}</th>'
    return f'<tbody data-role="{role}"><tr class="re-role">{head}{cells}</tr></tbody>'


def _live_table(roles: dict) -> str:
    head = "".join(f"<th>{name}</th>" for name in LIVE["HEAD"])
    body = "".join(_live_role(role, roles[role]) for role in ROLES)
    return (
        f'<div class="re-live-scroll"><table class="re-live-table"><thead><tr>{head}</tr></thead>{body}</table></div>'
    )


def _live(live: dict, now: float) -> str:
    state = live["state"]
    source = _chip(LIVE["TITLE"], LIVE["TONES"][state])
    if live["computed_at"] is not None:
        window = _span(None, LIVE["WINDOW"] + duration(live["computed_at"] - live["since"]))
        source += window + _when(now - live["computed_at"], LIVE["COMPUTED"], " ago")
    body = _live_table(live["roles"]) if state == "ok" else f'<p class="empty">{LIVE["STATES"][state]}</p>'
    return f'<div class="re-live"><p class="re-source">{source}</p>{body}</div>'


def _routing_editor(snapshot: dict) -> str:
    editor = snapshot["routing_editor"]
    state = editor["state"]
    body = _table(editor) if state == "ok" else f'<p class="empty">{STATES[state]}</p>'
    now = snapshot["generated_at_epoch"]
    notes = "".join(f"<li>{_e(note)}</li>" for note in NOTES)
    changes = _feed(editor["audit"], NO_CHANGES, lambda change: _change(change, now))
    live = _live(editor["live"], now)
    inner = f'{_source(editor, now)}{body}{live}<ul class="re-notes">{notes}</ul><h3 class="re-sub">{SUB}</h3>{changes}'
    return _panel("routing-editor", TITLE, inner)
