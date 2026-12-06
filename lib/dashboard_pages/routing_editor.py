from __future__ import annotations

import json

from lib.dashboard_pages.common import _b, _chip, _e, _feed, _panel, _span, _when, duration
from lib.dashboard_pages.efficiency import _half_up
from lib.dashboard_pages.settings import QUEUED, READ_ONLY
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
    "unknown-role": "a share setting or pool names an unsupported role",
    "unknown-difficulty": "a difficulty is not hard, any or easy",
    "bad-share": "a share is not a whole number from 0 to 100",
    "unknown-harness": "a harness is unknown or has no seat for a role it was given",
    "empty-pool": "a routing pool would have no harness on",
    "build-total": "the build shares do not total 100",
    "review-total": "the review shares do not total 100",
    "plan-total": "the plan shares do not total 100",
    "orchestrate-total": "the orchestrate shares do not total 100",
    "qa-total": "the qa shares do not total 100",
    "no-cross-family-reviewer": "a builder would have no reviewer from another model family",
    "bad-model": "a model name is invalid",
    "model-family-mismatch": "a model family cannot be resolved for its harness or conflicts with it",
    "bad-effort": "an effort must be low, medium, high, xhigh or max",
    "bad-name": "a mix name must be text of at most 120 characters without control characters",
    "duplicate-harness": "a role pool lists a harness more than once",
    "model-in-use": "that model is currently selected in an active routing role",
    "changed": "another change was saved first",
}
ERRORS = {
    "not-approver": "only the approver can change routing shares",
    "no-routing-config": "config/routing.yml could not be loaded",
    "no-orch-db": "the orchestrator database is not available",
    "routing-db": "the routing database could not be updated",
    "no-session": "your sign-in session expired; sign in again",
    "csrf": "session token did not match; reload and try again",
    "origin": "request origin was not allowed",
    "busy": "too many pending requests; wait a moment and try again",
    "not-found": "settings endpoint is not enabled here",
    "not-in-snapshot": "routing editor data was missing from the snapshot",
    "spool": "could not queue the request on the dashboard host",
    "bad-op": "unknown routing action",
    "bad-keys": "request fields were rejected",
    "bad-value": "request values were rejected",
    "network": "could not reach the dashboard server",
}
LIVE = {
    "TITLE": "live distribution",
    "TONES": {"ok": "ok", "missing": "muted", "invalid": "warn", "stale": "warn"},
    "WINDOW": "window ",
    "COMPUTED": "computed ",
    "HEAD": ("harness", "target", "model", "tickets", "risk-high", "plan-first"),
    "COUNTS": ("tickets", "risk_high", "plan_first"),
    "IDLE": "no data: no ticket ran in the window",
    "UNKNOWN": "unknown",
    "NOT_RECORDED": "not recorded",
    "OF": " of ",
    "BOTH": "a ticket run by two harnesses or models counts in both lines",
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
        "NO_CHANGES": NO_CHANGES, "TONES": TONES, "REASONS": REASONS, "ERRORS": ERRORS, "QUEUED": QUEUED,
        "READ_ONLY": READ_ONLY, "LIVE": LIVE,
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
    saved = editor["version"] is not None and not editor.get("shares_defaults")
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


def _live_pct(count: int, total: int) -> int | None:
    if count == 0:
        return None
    return 100 if count == total else min(99, max(1, _half_up(100 * count / total)))


def _live_cell(count: int, total: int) -> str:
    pct = _live_pct(count, total)
    share = "" if pct is None else _share(pct)
    return f'<td>{share}{_span("re-of", str(count) + LIVE["OF"] + str(total))}</td>'


def _live_target(editor: dict, seat: dict | None) -> str:
    if editor["state"] != "ok":
        return _span("muted", LIVE["UNKNOWN"])
    if seat is None or not seat["listed"]:
        return _span("muted", SEATS["na"][0])
    if not seat["on"]:
        return _span("muted", SEATS["off"][0])
    return _span("muted", LIST_ORDER) if seat["share"] is None else _share(seat["share"])


def _live_groups(editor: dict, role: str, counts: dict) -> list:
    totals = [counts[key] for key in LIVE["COUNTS"]]
    ran = counts["rows"]
    seats = {row["harness"]: row[role] for row in editor["rows"]}
    groups = []
    for harness in dict.fromkeys([*seats, *(row["harness"] for row in ran)]):
        seat = seats.get(harness)
        lines = [
            (row["model"], [(row[key], total) for key, total in zip(LIVE["COUNTS"], totals)])
            for row in ran if row["harness"] == harness
        ]
        if not lines and seat["listed"]:
            lines = [(seat["model"] or NO_MODEL, [(0, total) for total in totals])]
        if lines:
            groups.append((harness, _live_target(editor, seat), lines))
    return groups


def _live_line(head: str, model: str | None, cells: list) -> str:
    name = _span("muted", LIVE["NOT_RECORDED"]) if model is None else _span("re-model", model)
    return f"<tr>{head}<td>{name}</td>" + "".join(_live_cell(count, total) for count, total in cells) + "</tr>"


def _live_role(editor: dict, role: str, counts: dict) -> str:
    lines = ""
    if counts["tickets"]:
        cells = "".join(f"<td>{counts[key]}</td>" for key in LIVE["COUNTS"])
        for harness, target, group in _live_groups(editor, role, counts):
            span = len(group)
            head = f'<th scope="row" rowspan="{span}">{_e(harness)}</th><td rowspan="{span}">{target}</td>'
            lines += "".join(_live_line(head if i == 0 else "", *line) for i, line in enumerate(group))
    else:
        cells = f'<td colspan="3">{LIVE["IDLE"]}</td>'
    head = f'<th scope="rowgroup" colspan="3">{role}</th>'
    return f'<tbody data-role="{role}"><tr class="re-role">{head}{cells}</tr>{lines}</tbody>'


def _live_table(editor: dict) -> str:
    head = "".join(f"<th>{name}</th>" for name in LIVE["HEAD"])
    body = "".join(_live_role(editor, role, editor["live"]["roles"][role]) for role in ROLES)
    return (
        f'<div class="re-live-scroll"><table class="re-live-table"><thead><tr>{head}</tr></thead>{body}</table></div>'
    )


def _live(editor: dict, now: float) -> str:
    live = editor["live"]
    state = live["state"]
    source = _chip(LIVE["TITLE"], LIVE["TONES"][state])
    if live["computed_at"] is not None:
        window = _span(None, LIVE["WINDOW"] + duration(live["computed_at"] - live["since"]))
        source += window + _when(now - live["computed_at"], LIVE["COMPUTED"], " ago")
    if state == "ok":
        source += _span("muted", LIVE["BOTH"])
    body = _live_table(editor) if state == "ok" else f'<p class="empty">{LIVE["STATES"][state]}</p>'
    return f'<div class="re-live"><p class="re-source">{source}</p>{body}</div>'


def _routing_editor(snapshot: dict) -> str:
    editor = snapshot["routing_editor"]
    state = editor["state"]
    body = _table(editor) if state == "ok" else f'<p class="empty">{STATES[state]}</p>'
    now = snapshot["generated_at_epoch"]
    notes = "".join(f"<li>{_e(note)}</li>" for note in NOTES)
    changes = _feed(editor["audit"], NO_CHANGES, lambda change: _change(change, now))
    live = _live(editor, now)
    inner = f'{_source(editor, now)}{body}{live}<ul class="re-notes">{notes}</ul><h3 class="re-sub">{SUB}</h3>{changes}'
    return _panel("routing-editor", TITLE, inner)
