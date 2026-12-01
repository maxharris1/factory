"""The Inbox page (#2428): every ticket waiting on Max, once, under the kind of call it waits for.

`KINDS` maps each `Why` a ticket can wait on Max for to a heading and a tone;
`waiting-external` waits on someone else and has no kind. `js/inbox.js` is
the list's twin and reads the same table as `__INBOX_KINDS__`.
"""

from __future__ import annotations

import json
from typing import NamedTuple

from lib.dashboard_pages.common import _e, duration
from lib.dashboard_static import read_asset
from lib.max_actions import Why


class Kind(NamedTuple):
    heading: str
    whys: tuple[Why, ...]
    tone: str


KINDS = (
    Kind("Review stopped on a repeat", ("repeat-stop",), "wait"),
    Kind("A question for you", ("question",), "wait"),
    Kind("A criterion in dispute", ("unsat",), "wait"),
    Kind("Stopped, needs a call", ("stuck", "capped", "blocked"), "stop"),
    Kind("Waiting for your OK", ("awaiting-ok", "visual-qa-review"), "wait"),
    Kind("A plan to approve", ("plan-size",), "wait"),
)
_KIND_OF = {why: kind for kind in KINDS for why in kind.whys}

CSS = read_asset("css/inbox.css")
SCRIPT = read_asset("js/inbox.js").replace("__INBOX_KINDS__", json.dumps(
    [{"heading": kind.heading, "whys": kind.whys, "tone": kind.tone} for kind in KINDS], separators=(",", ":"),
).replace("<", "\\u003c"))


def row_key(row: dict) -> str:
    return f"{str(row.get('repo')).lower()}#{row.get('ticket_id')}"


def _kind(row: dict) -> Kind | None:
    return _KIND_OF.get((row.get("wait") or {}).get("why"))


def waiting_rows(snapshot: dict) -> list[dict]:
    seen: dict[str, dict] = {}
    for row in snapshot.get("tickets") or ():
        if _kind(row):
            seen.setdefault(row_key(row), row)
    return list(seen.values())


def groups(snapshot: dict) -> list[tuple[Kind, list[dict]]]:
    rows = waiting_rows(snapshot)

    def longest_first(row: dict) -> tuple[bool, float, str]:
        age = row.get("state_age_seconds")
        return age is None, -(age or 0), row_key(row)

    found = [(kind, sorted((row for row in rows if _kind(row) is kind), key=longest_first)) for kind in KINDS]
    return [(kind, kind_rows) for kind, kind_rows in found if kind_rows]


def _row(row: dict, kind: Kind) -> str:
    pr = row.get("pr")
    pr = f'<span class="in-pr">PR #{_e(pr)}</span>' if pr not in (None, "") else ""
    age = row.get("state_age_seconds")
    age = "unknown" if age is None else _e(duration(age))
    return (
        f'<li class="in-row" data-key="{_e(row_key(row))}"><span class="in-line">'
        f'<span class="in-tone {kind.tone}" aria-hidden="true"></span>'
        f'<span class="in-id">{_e(row.get("ticket_id"))}</span>{pr}<span class="in-age">{age}</span></span>'
        f'<span class="in-title">{_e(row.get("title") or "")}</span></li>'
    )


def _group(kind: Kind, rows: list[dict]) -> str:
    return (
        f'<section class="in-group" aria-label="{_e(kind.heading)}"><div class="in-head">'
        f'<h2 class="lab">{_e(kind.heading)}</h2><span class="in-n">{len(rows)}</span></div>'
        f'<ul class="in-rows">{"".join(_row(row, kind) for row in rows)}</ul></section>'
    )


def inbox_main(snapshot: dict) -> str:
    found = groups(snapshot)
    body = "".join(_group(kind, rows) for kind, rows in found) or '<p class="empty">Nothing is waiting on you.</p>'
    return (
        '<h1 class="vh">Inbox</h1>'
        f'<section class="in-list" id="in-list" aria-label="Decisions waiting on you">{body}</section>'
    )
