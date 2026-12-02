"""The Inbox page (#2428): every ticket waiting on Max, once, under the kind of call it waits for.

`KINDS` maps each `Why` a ticket can wait on Max for to a heading and a tone;
`waiting-external` waits on someone else and has no kind. `js/inbox.js` is
the list's twin and reads the same table as `__INBOX_KINDS__`.
"""

from __future__ import annotations

import json
from typing import NamedTuple

from lib.dashboard_pages.common import _e, _ticket, duration
from lib.dashboard_static import read_asset
from lib.max_actions import ACTIONS, ActionName, Why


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


class Option(NamedTuple):
    label: str
    consequence: str


OPTIONS: dict[ActionName, Option] = {
    "ok": Option("Merge OK", "Approves this head for merge."),
    "request-changes": Option("Request changes", "Sends your visual QA notes on this head to the builder for a fix."),
    "rerun-qa": Option("Re-run QA", "Runs visual QA again on this head."),
    "approve-plan": Option("Approve plan as-is", "Approves the plan at its size, and the builder starts."),
    "split": Option("Split", "Ends this ticket so the plan's proposed split can be filed as smaller tickets."),
    "another-round": Option(
        "Another round",
        "The builder resumes the fix and the reviewer checks again. At the round cap it also adds one round.",
    ),
    "answer": Option("Answer", "Posts your answer on the ticket's PR or issue. The builder continues."),
    "retry": Option("Requeue", "Queues the failed step again."),
    "resume": Option("Resume", "Resumes the blocked review."),
    "close": Option("Close", "Ends the ticket. The factory does no more work on it."),
    "hand-off": Option("Hand off", "The ticket leaves the factory with its PR open."),
}
OPTION_FOR_WHY: dict[tuple[ActionName, Why], Option] = {
    ("another-round", "unsat"): Option(
        "Fix round", "The criterion stands. The builder gets a fix round and the reviewer checks again. The round counts."
    ),
}


def _script_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":")).replace("<", "\\u003c")


CSS = read_asset("css/inbox.css")
SCRIPT = read_asset("js/inbox.js").replace("__INBOX_KINDS__", _script_json(
    [{"heading": kind.heading, "whys": kind.whys, "tone": kind.tone} for kind in KINDS],
)).replace("__INBOX_OPTIONS__", _script_json(
    {name: option._asdict() for name, option in OPTIONS.items()}
    | {f"{name} {why}": option._asdict() for (name, why), option in OPTION_FOR_WHY.items()},
)).replace("__INBOX_HEAD__", _script_json([name for name, spec in ACTIONS.items() if spec.head_bound]))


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
    age = row.get("state_age_seconds")
    age = "unknown" if age is None else _e(duration(age))
    return (
        f'<li class="in-row" data-key="{_e(row_key(row))}" tabindex="0"><span class="in-line">'
        f'<span class="in-tone {kind.tone}" aria-hidden="true"></span>'
        f'<span class="in-id">{_e(_ticket(row))}</span><span class="in-age">{age}</span></span>'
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
        '<h1 class="vh">Inbox</h1><div class="in-yours">'
        f'<section class="in-list" id="in-list" aria-label="Decisions waiting on you">{body}</section>'
        '<section class="in-card" id="in-card" aria-label="The decision">'
        '<p class="empty">Pick a row to see exactly what is asked.</p></section></div>'
    )
