"""The Inbox page (#2428): every ticket waiting on Max, once, under the kind of call it waits for.

`KINDS` maps each `Why` a ticket can wait on Max for to a heading and a tone;
`waiting-external` waits on someone else and has no kind. `js/inbox.js` is
the list's twin and reads the same table as `__INBOX_KINDS__`.
Inside a kind, rows that hold up other work come first, then urgent ones,
then the longest wait.
"""

from __future__ import annotations

import json
from typing import NamedTuple

from lib.account_requests import BROKER_OPS
from lib.dashboard_pages.backlog import ProjectOption, _blocker_key, _projects, _row_keys, _short_repo
from lib.dashboard_pages.common import _e, _ticket, duration
from lib.dashboard_pages.machine import QUEUED
from lib.dashboard_static import read_asset
from lib.dispatch.verdict.repeat import STOP_OPTIONS
from lib.item_owner import NOTE_LIMIT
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
    Kind("QA failed on its environment", ("qa-parked",), "stop"),
    Kind("Waiting for your OK", ("awaiting-ok", "visual-qa-review"), "wait"),
    Kind("A plan to approve", ("plan-size",), "wait"),
)
_KIND_OF = {why: kind for kind in KINDS for why in kind.whys}
CHIPS: dict[Why, str] = {
    "repeat-stop": "repeated finding",
    "question": "question",
    "unsat": "criterion disputed",
    "stuck": "stuck",
    "capped": "capped",
    "blocked": "blocked",
    "qa-parked": "QA parked",
    "awaiting-ok": "awaiting your OK",
    "visual-qa-review": "visual QA",
    "plan-size": "plan over size",
}


_STOP_OPTION = {option.name: option for options in STOP_OPTIONS.values() for option in options}


class Option(NamedTuple):
    label: str
    consequence: str
    ask: str | None = None


OPTIONS: dict[ActionName, Option] = {
    "ok": Option("Merge OK", "Approves this head for merge."),
    "request-changes": Option(
        "Request changes",
        "Sends your visual QA notes on this head to the builder for a fix.",
        "Your words for Request changes.",
    ),
    "rerun-qa": Option("Re-run QA", "Runs visual QA again on this head."),
    "approve-plan": Option("Approve plan as-is", "Approves the plan at its size, and the builder starts."),
    "split": Option("Split", "Ends this ticket so the plan's proposed split can be filed as smaller tickets."),
    "change-criterion": Option(
        _STOP_OPTION["Change the criterion"].name,
        _STOP_OPTION["Change the criterion"].consequence,
        "The new wording of the criterion. The reviewer checks this head against it at the same round.",
    ),
    "another-round": Option(
        "Another round",
        "The builder resumes the fix and the reviewer checks again. At the round cap it also adds one round.",
    ),
    "overrule": Option(_STOP_OPTION["Overrule the finding"].name, _STOP_OPTION["Overrule the finding"].consequence),
    "split-stop": Option(_STOP_OPTION["Split"].name, _STOP_OPTION["Split"].consequence),
    "answer": Option(
        "Custom reply",
        "Posts your answer on the ticket's PR or issue. The builder continues.",
        "Your answer, in your words. It is posted on the PR for the builder.",
    ),
    "retry": Option("Requeue", "Queues the failed step again."),
    "resume": Option("Resume", "Resumes the blocked review."),
    "waive-qa": Option("Waive QA", "Waives QA for this head only. The review resumes and the approve ships without a QA run."),
    "close": Option("Close", "Ends the ticket. The factory does no more work on it."),
    "hand-off": Option("Hand off", "The ticket leaves the factory with its PR open."),
}
OPTION_FOR_WHY: dict[tuple[ActionName, Why], Option] = {
    ("another-round", "unsat"): Option(
        "Fix round", "The criterion stands. The builder gets a fix round and the reviewer checks again. The round counts."
    ),
    ("answer", "qa-parked"): Option(
        "Resume QA",
        "Posts your answer and runs QA again on this head.",
        "Your words. They are posted on the PR, and QA runs again.",
    ),
}


class Need(NamedTuple):
    label: str
    tone: str


MAY_NEED_YOU = Need("may need you", "wait")
NO_CALL = Need("no call from you", "calm")


class Cause(NamedTuple):
    key: str
    title: str
    reasons: tuple[str, ...]
    link: tuple[str, str] | None
    why: str
    need: Need


CAUSES = (
    Cause("gate", "A ticket that others wait on is not in the factory", ("critical-path-blocker",),
          ("backlog.html", "See them in the backlog →"),
          "Tickets behind it can never start until it is fed or closed.", MAY_NEED_YOU),
    Cause("ci", "CI never started on a pushed head", ("ci-silent",), ("index.html#fl-ci", "See the CI lane →"),
          "The PR sits in Build with checks pending.", NO_CALL),
    Cause("cap", "A review went past its round cap",
          ("ready-after-cap", "changes-requested-after-cap", "unannounced-head-after-cap"), None,
          "The ticket cannot move until a round is granted or it ends.", MAY_NEED_YOU),
    Cause("intake", "The feeder refused a ticket's body", ("intake-refused",), ("backlog.html", "See them in the backlog →"),
          "The ticket will not be fed until its body is fixed.", MAY_NEED_YOU),
)


def _script_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":")).replace("<", "\\u003c")


CSS = read_asset("css/inbox.css")
SCRIPT = read_asset("js/inbox.js").replace("__INBOX_KINDS__", _script_json(
    [{"heading": kind.heading, "whys": kind.whys, "tone": kind.tone} for kind in KINDS],
)).replace("__INBOX_CHIPS__", _script_json(CHIPS)).replace("__INBOX_OPTIONS__", _script_json(
    {name: option._asdict() for name, option in OPTIONS.items()}
    | {f"{name} {why}": option._asdict() for (name, why), option in OPTION_FOR_WHY.items()},
)).replace("__INBOX_HEAD__", _script_json([name for name, spec in ACTIONS.items() if spec.head_bound])).replace(
    "__INBOX_STOP__", _script_json([name for name, spec in ACTIONS.items() if spec.stop_bound])).replace(
    "__INBOX_WORDS__", _script_json([name for name, spec in ACTIONS.items() if spec.needs_words])).replace(
    "__INBOX_CAUSES__", _script_json([
        {"key": cause.key, "title": cause.title, "reasons": cause.reasons,
         "link": cause.link and {"href": cause.link[0], "label": cause.link[1]},
         "why": cause.why, "need": cause.need._asdict()} for cause in CAUSES])).replace(
    "__INBOX_QUEUED__", _script_json(QUEUED)).replace("__INBOX_NOTE_LIMIT__", str(NOTE_LIMIT)).replace(
    "__INBOX_BROKER_OPS__", _script_json(sorted(BROKER_OPS)))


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


def _who(row: dict, fallback: str) -> str:
    owner = row.get("owner")
    who = owner.get("who") if isinstance(owner, dict) else None
    return who if who in ("approver", "driver") else fallback


def wait_owner(row: dict) -> str:
    return _who(row, "approver")


def flag_owner(row: dict) -> str:
    return _who(row, "driver")


def yours_waiting(snapshot: dict) -> int:
    rows = snapshot.get("driver_inbox")
    flags = rows if isinstance(rows, list) else ()
    return (sum(wait_owner(row) == "approver" for row in waiting_rows(snapshot))
            + sum(flag_owner(row) == "approver" for row in flags))


def _approver_waits(snapshot: dict) -> list[dict]:
    return [row for row in waiting_rows(snapshot) if wait_owner(row) == "approver"]


def repo_chips(snapshot: dict, repo: str = "") -> list[ProjectOption]:
    chips = _projects(_approver_waits(snapshot))
    wanted = repo.casefold()
    if not wanted or any(opt.repo.casefold() == wanted for opt in chips):
        return chips
    names = [opt.repo for opt in chips] + [repo]
    short_counts: dict[str, int] = {}
    for name in names:
        skey = _short_repo(name).casefold()
        short_counts[skey] = short_counts.get(skey, 0) + 1
    return [
        ProjectOption(name, name if short_counts[_short_repo(name).casefold()] > 1 else _short_repo(name))
        for name in names
    ]


def groups(snapshot: dict, repo: str = "", *, unblocks: bool = False) -> list[tuple[Kind, list[dict]]]:
    flags = snapshot.get("driver_inbox")
    feeder_keys = {_blocker_key(entry) for item in (snapshot.get("feeder") or {}).get("items") or ()
                   for entry in item.get("blocked_by") or ()}
    critical_keys = feeder_keys | {key for flag in (flags if isinstance(flags, list) else ())
                                   if flag.get("reason") == "critical-path-blocker" for key in _row_keys(flag)}

    rows = _approver_waits(snapshot)
    if repo:
        wanted = repo.casefold()
        rows = [row for row in rows if str(row.get("repo") or "").casefold() == wanted]
    if unblocks:
        rows = [row for row in rows if _row_keys(row) & feeder_keys]

    def rank(row: dict) -> tuple[bool, bool, bool, float, str]:
        critical = bool(_row_keys(row) & critical_keys)
        age = row.get("state_age_seconds")
        return not critical, not row.get("urgent"), age is None, -(age or 0), row_key(row)

    found = [(kind, sorted((row for row in rows if _kind(row) is kind), key=rank)) for kind in KINDS]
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


def driver_waiting(snapshot: dict) -> int | None:
    rows = snapshot.get("driver_inbox")
    if not isinstance(rows, list):
        return None
    more = ((snapshot.get("attention") or {}).get("driver") or {}).get("more", 0)
    return (sum(wait_owner(row) == "driver" for row in waiting_rows(snapshot))
            + sum(flag_owner(row) == "driver" for row in rows) + more)


def machine_down(snapshot: dict) -> int | None:
    health = snapshot.get("health") or {}
    down = sum(row.get("configured") is not False and row["state"] == "down" for row in health.get("components") or [])
    if not health.get("known"):
        return down or None
    return down


def gated(snapshot: dict) -> int | None:
    feeder = snapshot.get("feeder")
    if feeder is None:
        return None
    return sum(item.get("state") == "waiting-blocked" for item in feeder.get("items") or [])


class Owner(NamedTuple):
    key: str
    label: str
    count: int | None
    note: str
    href: str | None
    hot: bool


def owners(snapshot: dict) -> list[Owner]:
    you = yours_waiting(snapshot)
    down = machine_down(snapshot)
    machine = {None: "its state is unknown →", 0: "nothing is down →"}.get(down, "out of reach: fix it there →")
    return [
        Owner("yours", "Yours", you, "a call only you can make", None, you > 0),
        Owner("driver", "The driver's", driver_waiting(snapshot), "flagged for the driver", None, False),
        Owner("another", "On another ticket", gated(snapshot), "see what each one waits for →", "backlog.html", False),
        Owner("machine", "The machine", down, machine, "machine.html", bool(down)),
    ]


def _owner(owner: Owner) -> str:
    if owner.href:
        tag, attrs = "a", f' href="{owner.href}"'
    else:
        tag, attrs = "button", f' type="button" aria-pressed="{"true" if owner.key == "yours" else "false"}"'
    hot = " hot" if owner.hot else ""
    count = "unknown" if owner.count is None else owner.count
    return (
        f'<{tag} class="in-own"{attrs} data-owner="{owner.key}"><span class="in-own-n{hot}">{count}</span>'
        f'<b>{_e(owner.label)}</b><span class="in-own-note">{_e(owner.note)}</span></{tag}>'
    )


def _filters(chips: list[ProjectOption], repo: str, unblocks: bool = False) -> str:
    if not chips and not unblocks:
        return ""
    wanted = repo.casefold()
    buttons = "".join(
        f'<button class="in-filter" type="button" data-repo="{_e(opt.repo)}" '
        f'aria-pressed="{"true" if wanted and opt.repo.casefold() == wanted else "false"}">{_e(opt.label)}</button>'
        for opt in chips
    )
    buttons += (
        '<button class="in-filter" type="button" data-filter="unblocks" '
        f'aria-pressed="{"true" if unblocks else "false"}">Unblocks others</button>'
    )
    return f'<div class="in-filters" role="group" aria-label="Filter the list">{buttons}</div>'


def inbox_main(snapshot: dict, *, repo: str = "", unblocks: bool = False) -> str:
    chips = repo_chips(snapshot, repo)
    found = groups(snapshot, repo, unblocks=unblocks)
    if found:
        content = "".join(_group(kind, rows) for kind, rows in found)
    elif repo or unblocks:
        content = '<p class="empty">Nothing matches these chips.</p>'
    else:
        flags = snapshot.get("driver_inbox")
        empty = (
            "No decision is waiting on you."
            if isinstance(flags, list) and any(flag_owner(row) == "approver" for row in flags)
            else "Nothing is waiting on you."
        )
        content = f'<p class="empty">{empty}</p>'
    body = _filters(chips, repo, unblocks) + content
    return (
        '<div class="in-top"><h1 class="in-h1">Inbox</h1><span class="in-lede">Everything that is waiting, '
        'by who has to act. Pick one to see exactly what is asked.</span></div>'
        f'<div class="in-owners" id="in-owners">{"".join(_owner(owner) for owner in owners(snapshot))}</div>'
        '<div class="in-yours" id="in-yours">'
        f'<section class="in-list" id="in-list" aria-label="Decisions waiting on you">{body}</section>'
        '<section class="in-card" id="in-card" aria-label="The decision">'
        '<p class="empty">Pick a row to see exactly what is asked.</p></section></div>'
        '<section class="in-driver" id="in-driver" aria-label="The driver&#x27;s flags" hidden></section>'
        '<div class="in-toast" id="in-toast" role="status" hidden></div>'
    )
