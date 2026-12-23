from __future__ import annotations

import json
import re
from collections import Counter
from itertools import groupby
from typing import NamedTuple

from lib.dashboard_flow import (
    EARNED_IN, NOT_FACTORY_STEPS, PHASE_OVERRIDES, PHASES, PIPELINE, ticket_phase, ticket_phases,
)
from lib.dashboard_pages.backlog import FEEDER_WAITING
from lib.dashboard_pages.common import (
    _BOTS, _JOB_STATE, _chip, _e, _num, _panel, _short, _span, _thread_key, checks_href, checks_named, duration,
    px_job_strip, px_strip, qa_lane_id, qa_lane_page_href, ticket_page_href,
)
from lib.dashboard_pages.slots import TILE_STATE
from lib.dashboard_static import read_asset

CSS = read_asset("css/tickets.css") + read_asset("css/tickets_tree.css")
SCRIPT = read_asset("js/tickets_tree_layout.js") + read_asset("js/tickets_tree.js") + read_asset("js/tickets.js")

STRIP_HEIGHT = 6
TABLE_CAP = 14
RELAY_WINDOW = 6
_VERDICT = {"routed": "accent", "shipped": "ok", "stale": "muted", "rejected": "warn",
            "stuck": "bad", "blocked": "bad", "waiting": "warn", "unstuck": "accent", "other": "muted"}
_NEEDS_ME = {"waiting", "stopped", "stale"}
VIEWS = (("board", "board"), ("table", "table"), ("tree", "tree"))
STATES = ("open", "shipped", "stopped")
LOG_FILTERS = (("all", "all"), ("needs", "needs me"), ("shipped", "shipped"), ("wakes", "grok wakes"))
SEARCH_HINT = "a ticket id, a PR number, or words from the title"
LOG_SUB = "every handoff and verdict, one line per ticket, newest first"
NO_ROWS = '<tr class="mc-tk-empty-row"><td class="mc-tk-empty" colspan="6">no open tickets</td></tr>'
_ROUND = re.compile(r"([0-9]+)/([0-9]+)")
_SEP = '<span class="mc-tk-sep" aria-hidden="true">→</span>'
_DOT_SEP = '<span class="mc-tk-sep" aria-hidden="true">·</span>'
GLYPH_TINT = "#a9b1d6"
PHASE_GLYPH = {
    "Ask": {"effect": "twinkle", "seed": 71},
    "Plan": {"effect": "field", "seed": 72},
    "Build": {"effect": "fill", "progress": 0.6, "seed": 73},
    "Review": {"effect": "scan", "seed": 74},
    "Ship": {"effect": "off", "done": True, "seed": 75},
    "Stop": {"effect": "static", "tint": "#f7768e", "seed": 76},
}
WAITING = ("awaiting-ok", "waiting-max")
CARD_KINDS = {
    "live": {"group": 0, "source": "live", "age": "elapsed_seconds"},
    "stale": {"group": 0, "source": "live", "age": "elapsed_seconds"},
    "queued": {"group": 1, "source": "queued", "age": "age_seconds"},
    "idle": {"group": 2, "source": "ticket", "age": "state_age_seconds"},
}
CAP = 6
SHELF_NEWEST = 10
SHELF_PHONE = 5
SHELF_PAGE = 50
STOPPED_WINDOW_SECONDS = 24 * 3600
FIND_MAX = 8
JOB_CHIPS = {
    **{name: TILE_STATE[name]["chip"] for name in ("claimed", "stale", "dead")},
    "runner-gone": list(_JOB_STATE["runner-gone"]),
    "overdue": ["overdue", "bad"],
}
_WAIT_TINT = "#ff9e64"
_EMPTY = {"Ask": "nothing waiting on questions", "Stop": "nothing stopped"}
COLUMNS = (*PIPELINE, "Stop")
COLUMN_NAMES = {"Stop": "Stopped"}

_WHY_SHORT = {
    "question": "a question",
    "repeat-stop": "repeated finding",
    "unsat": "criterion disputed",
    "capped": "round cap reached",
    "awaiting-ok": "merge OK",
    "visual-qa-review": "visual QA",
    "plan-size": "plan size",
    "blocked": "blocked",
    "stuck": "stuck",
    "qa-parked": "QA parked",
    "waiting-external": "someone else",
}


def _phase_glyph(phase: str) -> dict:
    return {"tint": GLYPH_TINT, **PHASE_GLYPH[phase], "cell": 2, "height": 16}


def board_constants() -> dict:
    return {
        "columns": COLUMNS, "names": COLUMN_NAMES, "phases": PHASES, "overrides": PHASE_OVERRIDES,
        "not_factory_steps": sorted(NOT_FACTORY_STEPS),
        "earned_in": [{"from": a, "to": b, "need": need} for (a, b), need in EARNED_IN.items()],
        "chips": JOB_CHIPS, "kinds": CARD_KINDS, "cap": CAP, "shelf_newest": SHELF_NEWEST, "shelf_page": SHELF_PAGE,
        "shelf_phone": SHELF_PHONE, "find_max": FIND_MAX, "stopped_window": STOPPED_WINDOW_SECONDS,
        "glyphs": {phase: _phase_glyph(phase) for phase in PHASE_GLYPH},
    }


def phase_table(chart: dict | None) -> dict:
    phases = ticket_phases(chart)

    def states(phase: str) -> list[str]:
        return [name for name, found in phases.items() if found == phase]

    return {
        "states": phases,
        "columns": [
            {
                "phase": phase, "name": COLUMN_NAMES.get(phase, phase), "states": states(phase),
                "glyph": _phase_glyph(phase),
            }
            for phase in COLUMNS
        ] if phases else [],
    }


def _key(row: dict) -> str:
    return f"{row['repo']}#{row['ticket_id']}"


def _join(row: dict) -> str:
    return _key(row).casefold()


def _first(rows: list | None) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for row in rows or ():
        found.setdefault(_join(row), row)
    return found


def _qa_lanes_by_ticket(snapshot: dict) -> dict[str, list[dict]]:
    lanes: dict[str, list[dict]] = {}
    for lane in (snapshot.get("qa") or {}).get("lanes") or ():
        if lane and qa_lane_id(lane) and qa_lane_page_href(lane):
            lanes.setdefault(_join(lane), []).append(lane)
    return lanes


def _kind(live: dict | None, queued: dict | None) -> str:
    if live:
        return "stale" if live.get("job_state") == "stale" else "live"
    return "queued" if queued else "idle"


def _rank(card: dict) -> tuple:
    kind = CARD_KINDS[card["kind"]]
    age = card[kind["source"]].get(kind["age"])
    return kind["group"], age is None, -(age or 0)


def _closed_long_ago(ticket: dict) -> bool:
    age = ticket.get("state_age_seconds")
    return ticket["state"] == "abandoned" and age is not None and age >= STOPPED_WINDOW_SECONDS


def _ship_rank(card: dict) -> tuple:
    at = card["ticket"].get("shipped_at")
    return at is None, -(at or 0), _key(card["ticket"])


def board(snapshot: dict, project: str | None = None) -> dict:
    table = phase_table(snapshot.get("statechart"))
    rows = snapshot["tickets"]
    counts = Counter(row["repo"] for row in rows)
    live: dict[str, dict] = {}
    for row in snapshot["running"]:
        best = live.get(_join(row))
        if best is None or (row.get("elapsed_seconds") or 0) < (best.get("elapsed_seconds") or 0):
            live[_join(row)] = row
    queued = _first(snapshot["queued"])
    verdicts = _first(snapshot["poller"].get("verdicts"))
    reasons = {key: row.get("reason") for key, row in _first(snapshot["stuck"]["tickets"]).items()}
    qa: dict[str, list[dict]] = {}
    for run in snapshot.get("qa", {}).get("runs", []):
        qa.setdefault(_join(run), []).append(run)
    generated = snapshot.get("generated_at_epoch")
    cards = [
        {
            "ticket": row,
            "phase": ticket_phase(table["states"], row["state"], row["stuck"]),
            "live": live.get(_join(row)),
            "queued": queued.get(_join(row)),
            "kind": _kind(live.get(_join(row)), queued.get(_join(row))),
            "verdict": verdicts.get(_join(row)),
            "reason": reasons.get(_join(row)),
            "qa": qa.get(_join(row), []),
            "ago": None if row.get("shipped_at") is None or generated is None else generated - row["shipped_at"],
        }
        for row in rows
        if project in (None, row["repo"])
    ]
    tracked = len(cards)
    cards = [card for card in cards if not _closed_long_ago(card["ticket"])]
    columns = []
    for col in table["columns"]:
        ranked = sorted((c for c in cards if c["phase"] == col["phase"]), key=_rank)
        columns.append({**col, "cards": ranked, "shown": ranked[:CAP], "more": ranked[CAP:]})
    busy = [col["phase"] for col in columns if any(c["kind"] in ("live", "stale") for c in col["cards"])]
    filled = [col["phase"] for col in columns if col["cards"]]
    tiles = sorted((c for c in cards if c["phase"] == "Shipped"), key=_ship_rank)
    handed = sum(c["ticket"].get("shipped_how") == "handed-off" for c in tiles)
    return {
        "projects": sorted(counts.items(), key=lambda item: (-item[1], _short(item[0]), item[0])),
        "total": len(rows),
        "tracked": tracked,
        "available": bool(table["columns"]),
        "open": sum(len(col["cards"]) for col in columns),
        "shipped": len(tiles),
        "columns": columns,
        "start": (busy + filled + [COLUMNS[0]])[0],
        "shelf": {
            "merged": len(tiles) - handed, "handed": handed, "tiles": tiles,
            "newest": tiles[:SHELF_NEWEST], "earlier": tiles[SHELF_NEWEST:],
        },
    }


class TicketsCard(NamedTuple):
    key: str
    label: str
    pr: str
    href: str
    status: str
    age_prefix: str
    age_seconds: int | None
    tone: str
    strip: str
    qa_lanes: tuple[dict, ...] = ()
    cloud: bool = False


class TicketsRow(NamedTuple):
    key: str
    label: str
    pr: str
    href: str
    title: str
    where: str
    tone: str
    wait_text: str
    wait_tone: str
    round_text: str
    age_seconds: int | None


class TicketsColumn(NamedTuple):
    phase: str
    name: str
    states: tuple[str, ...]
    count: int
    shown: tuple[TicketsCard, ...]
    more: tuple[TicketsCard, ...]
    empty: str


class ShippedTile(NamedTuple):
    key: str
    label: str
    pr: str
    href: str
    round: int
    ago: int | None


class ShippedShelf(NamedTuple):
    total: int
    merged: int
    handed: int
    newest: tuple[ShippedTile, ...]
    earlier: tuple[ShippedTile, ...]


class LogLine(NamedTuple):
    thread: dict
    ending_kind: str | None


class LogFold(NamedTuple):
    key: str
    threads: tuple[dict, ...]
    ending_kind: str | None
    min_age: int | None
    max_age: int | None


class StateCounts(NamedTuple):
    backlog: int
    open: int
    shipped: int
    stopped: int


class TicketsView(NamedTuple):
    available: bool
    open: int
    columns: tuple[TicketsColumn, ...]
    rows: tuple[TicketsRow, ...]
    shelf: ShippedShelf
    log_items: tuple[LogLine | LogFold, ...]
    total: int
    projects: tuple[tuple[str, int], ...]
    counts: StateCounts


def _id_parts(row: dict) -> tuple[str, str]:
    first = str(row["source"]).removeprefix("#") if row.get("source") else str(row["ticket_id"])
    pr = row.get("pr")
    pr_text = f"PR #{pr}" if pr is not None and str(pr) and str(pr) != first else ""
    return f"{_short(row['repo'])}#{first}", pr_text


def _id_html(label: str, pr: str) -> str:
    return f'{_e(label)} <span class="mc-tk-pr">{_e(pr)}</span>' if pr else _e(label)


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


def _waiting_owner(ticket: dict) -> str | None:
    if ticket["state"] == "waiting-max":
        return None
    return ticket.get("waiting_on") or None


def _strip(card: dict) -> str:

    ticket, live = card["ticket"], card["live"]
    key = f"mc-tk-{_key(ticket)}"
    if card["phase"] == "Stop":
        return px_strip(key, state="stuck", height=STRIP_HEIGHT)
    if ticket["state"] in WAITING or _waiting_owner(ticket) or (ticket.get("ci_wait") and not (live or card["queued"])):
        return px_strip(key, effect="static", tint=_WAIT_TINT, height=STRIP_HEIGHT)
    if card["kind"] == "queued":
        return px_strip(
            key, effect="conveyor", tint="bot", bot=card["queued"]["recipient"], still=True, height=STRIP_HEIGHT
        )
    if live:
        return px_job_strip(live, height=STRIP_HEIGHT)
    return px_strip(key, state="unknown", height=STRIP_HEIGHT)


def _card_model(card: dict, qa_lanes: tuple[dict, ...] = ()) -> TicketsCard:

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
    elif ticket["state"] in WAITING or _waiting_owner(ticket):
        owner = _waiting_owner(ticket)
        status, tone, age_prefix, age_seconds = (
            f"on {owner}" if owner else "on you", "warn", "", ticket.get("state_age_seconds"),
        )
    elif ticket.get("ci_wait"):
        status, tone, age_prefix, age_seconds = ("waiting on CI", "warn", "", ticket["ci_wait"].get("waiting_seconds"))
    else:
        status, tone, age_prefix, age_seconds = (ticket["state"], "muted", "", ticket.get("state_age_seconds"))
    label, pr = _id_parts(ticket)
    is_cloud = bool(
        (live and live.get("venue") == "cloud" and live.get("recipient") != "qa")
        or (not live and queued and queued.get("venue") == "cloud" and queued.get("recipient") != "qa")
    )
    return TicketsCard(
        key=_key(ticket),
        label=label,
        pr=pr,
        href=ticket_page_href(ticket),
        status=status,
        age_prefix=age_prefix,
        age_seconds=age_seconds,
        tone=tone,
        strip=_strip(card),
        qa_lanes=qa_lanes,
        cloud=is_cloud,
    )


def _row_round(ticket: dict, job: dict | None) -> str:
    rnd = job.get("round") if job else None
    match = _ROUND.fullmatch(rnd or "")
    if match:
        return f"{match.group(1)} / {match.group(2)}"
    if ticket.get("round"):
        return str(ticket["round"])
    return "—"


def _row_model(card: dict, card_model: TicketsCard) -> TicketsRow:
    ticket, live, queued, kind = card["ticket"], card["live"], card["queued"], card["kind"]
    wait = ticket.get("wait") or {}
    why = wait.get("why")
    why_text = _WHY_SHORT.get(why, why) if why else ""

    if card["phase"] == "Stop":
        if ticket["stuck"] and ticket["state"] != "stuck":
            where = f"stuck in {ticket['state']}"
        else:
            where = "stuck" if ticket["stuck"] else ticket["state"]
    elif live:
        if live.get("venue") == "cloud" and live.get("recipient") != "qa":
            where = f"{ticket['state']} · {live['recipient']} in ☁ cloud"
        else:
            dev = f" on {live['device']}" if live.get("device") else ""
            where = f"{ticket['state']} · {live['recipient']}{dev}"
    elif kind == "queued":
        if queued and queued.get("venue") == "cloud" and queued.get("recipient") != "qa":
            where = f"{ticket['state']} · queued (☁ cloud)"
        else:
            where = f"{ticket['state']} · queued"
    elif ticket.get("ci_wait"):
        where = f"{ticket['state']} · {checks_named(ticket['ci_wait'])}"
    else:
        where = ticket["state"]

    if card["phase"] == "Stop":
        wait_tone = "bad"
        if why == "waiting-external":
            wait_text = "someone else"
        elif why_text:
            wait_text = f"you · {why_text}"
        elif card.get("reason"):
            wait_text = f"you · {card['reason']}"
        else:
            wait_text = "you"
    elif live:
        if card_model.tone == "live":
            wait_tone = "muted"
            wait_text = "nothing: being worked"
        else:
            wait_tone = card_model.tone
            wait_text = card_model.status
    elif kind == "queued":
        wait_tone = "muted"
        wait_text = f"queued · {queued['recipient']}"
    elif ticket["state"] in WAITING or why or _waiting_owner(ticket):
        wait_tone = "warn"
        wait_owner = _waiting_owner(ticket) or "you"
        if why == "waiting-external":
            wait_text = "someone else"
        elif why_text:
            wait_text = f"{wait_owner} · {why_text}"
        else:
            wait_text = wait_owner
    elif ticket.get("ci_wait"):
        wait_tone = "warn"
        sec = ticket["ci_wait"].get("waiting_seconds")
        wait_text = f"a CI runner · {duration(sec)}" if sec is not None else "a CI runner"
    else:
        wait_tone = "muted"
        wait_text = "—"

    return TicketsRow(
        key=card_model.key,
        label=card_model.label,
        pr=card_model.pr,
        href=card_model.href,
        title=ticket.get("title") or "no title recorded",
        where=where,
        tone=card_model.tone,
        wait_text=wait_text,
        wait_tone=wait_tone,
        round_text=_row_round(ticket, live or queued),
        age_seconds=ticket.get("state_age_seconds"),
    )


def _tile_model(card: dict) -> ShippedTile:

    ticket = card["ticket"]
    label, pr = _id_parts(ticket)
    return ShippedTile(
        key=_key(ticket),
        label=label,
        pr=pr,
        href=ticket_page_href(ticket),
        round=ticket["round"],
        ago=card["ago"],
    )


def _ending_kind(at: dict) -> str | None:
    live_state = at["running"]["job_state"] if at["running"] else None
    rests = at["now"]["kind"] if at["now"] else None
    if live_state == "running":
        return "running"
    if live_state in ("stale", "dead"):
        return "stale"
    if at["queued"] is not None:
        return "queued"
    if rests == "stopped":
        return "stopped"
    if rests == "shipped" and not at["said"]:
        return "shipped"
    if rests == "idle" and bool(at["now"].get("waiting_on")):
        return "waiting"
    if rests == "idle":
        return "idle"
    return None


def _place_untimed(ordered: list[dict], verdicts: list[dict]) -> None:
    for index, step in enumerate(verdicts):
        if step["at"] is not None:
            continue
        previous = verdicts[index - 1] if index else None
        at = next(i for i, s in enumerate(ordered) if s is previous) + 1 if previous else 0
        ordered.insert(at, step)


def _live_rows(snapshot: dict) -> tuple[dict[str, dict], dict[str, dict]]:
    running: dict[str, dict] = {}
    for row in snapshot["running"]:
        key = _thread_key(row)
        if key not in running or (row.get("elapsed_seconds") or 0) < (running[key].get("elapsed_seconds") or 0):
            running[key] = row
    queued: dict[str, dict] = {}
    for row in snapshot["queued"]:
        queued.setdefault(_thread_key(row), row)
    return running, queued


def relay_threads(snapshot: dict) -> list[dict]:
    running, queued = _live_rows(snapshot)
    found = []
    for item in snapshot["relay"]["threads"]:
        handoffs = [{"type": "handoff", "row": row, "at": row["age_seconds"], "tie": -index}
                    for index, row in enumerate(item["handoffs"])]
        verdicts = sorted(({"type": "verdict", "row": row, "at": row.get("age_seconds"), "tie": row["seq"]}
                           for row in item["verdicts"]), key=lambda s: s["row"]["seq"])
        ordered = sorted(
            (step for step in [*handoffs, *verdicts] if step["at"] is not None),
            key=lambda step: (-step["at"], step["type"] == "verdict", step["tie"]),
        )
        _place_untimed(ordered, verdicts)
        kinds = {(step["type"], step["row"]["kind"]) for step in ordered}
        key = _thread_key(item)
        at = {"running": running.get(key), "queued": queued.get(key), "now": item.get("now"),
              "said": bool(ordered) and (ordered[-1]["type"], ordered[-1]["row"]["kind"]) == ("verdict", "shipped")}
        name = _ending_kind(at)
        found.append({
            "key": key, "ref": item, "steps": ordered, "at": at,
            "needs": name in _NEEDS_ME,
            "wakes": ("handoff", "bot_to_bot") in kinds,
            "shipped": name == "shipped" or ("verdict", "shipped") in kinds,
        })
    return found


def _stale_cause(row: dict) -> str:
    cause = _JOB_STATE.get(str(row.get("stale_cause")))
    return cause[0] if cause else str(row["job_state"])


def _fold_key(thread: dict, kind: str | None) -> str | None:
    if kind == "running":
        return None
    step_keys = [
        ["h", step["row"]["action"], step["row"].get("kind") or ""]
        if step["type"] == "handoff"
        else ["v", step["row"]["chip"] or step["row"]["kind"], step["row"]["words"] or step["row"]["outcome"]]
        for step in thread["steps"]
    ]
    at = thread["at"]
    now = at["now"]
    if kind == "stopped":
        end_key = ["stopped", now["state"], now.get("stopped_in") or ""]
    elif kind == "shipped":
        end_key = ["shipped", "shipped", "handed off" if now.get("how") == "handed-off" else "merged"]
    elif kind == "waiting":
        end_key = ["waiting", now.get("state") or "", now.get("waiting_on") or ""]
    elif kind == "idle":
        end_key = ["idle", "", now["state"]]
    elif kind == "queued":
        end_key = ["queued", "queued", at["queued"]["action"]]
    elif kind == "stale":
        end_key = ["stale", at["running"].get("job_state") or "", _stale_cause(at["running"]), at["running"]["action"]]
    else:
        end_key = ["none", "", ""]
    return json.dumps([step_keys, end_key], separators=(",", ":"), ensure_ascii=False)


def _thread_age(thread: dict, kind: str | None) -> int | None:
    at = thread["at"]
    age: int | None = None
    if kind in ("stopped", "shipped", "waiting", "idle") and at["now"]:
        age = at["now"].get("age_seconds")
    elif kind == "queued" and at["queued"]:
        age = at["queued"].get("age_seconds")
    elif kind == "stale" and at["running"]:
        age = at["running"].get("heartbeat_age_seconds")
        if age is None:
            age = at["running"].get("elapsed_seconds")
    if age is not None:
        return age
    timed = [step["at"] for step in thread["steps"] if step["at"] is not None]
    return min(timed) if timed else None


def fold_threads(threads: list[dict]) -> tuple[LogLine | LogFold, ...]:
    tagged = [(t, _ending_kind(t["at"])) for t in threads]
    groups: dict[str, list[tuple[dict, str | None]]] = {}
    keys: list[str | None] = []
    for thread, kind in tagged:
        key = _fold_key(thread, kind)
        keys.append(key)
        if key is not None:
            groups.setdefault(key, []).append((thread, kind))

    items: list[LogLine | LogFold] = []
    seen: set[str] = set()
    for (thread, kind), key in zip(tagged, keys):
        if key is None or len(groups[key]) < 2:
            items.append(LogLine(thread=thread, ending_kind=kind))
            continue
        if key in seen:
            continue
        seen.add(key)
        grouped = groups[key]
        ages = [a for t, k in grouped if (a := _thread_age(t, k)) is not None]
        items.append(
            LogFold(
                key=key,
                threads=tuple(t for t, _ in grouped),
                ending_kind=kind,
                min_age=min(ages) if ages else None,
                max_age=max(ages) if ages else None,
            )
        )
    return tuple(items)


def view_model(snapshot: dict, project: str | None = None) -> TicketsView:

    found = board(snapshot, project)
    qa_lanes = _qa_lanes_by_ticket(snapshot)
    columns = []
    rows = []
    for col in found["columns"]:
        shown = tuple(_card_model(card, tuple(qa_lanes.get(_join(card["ticket"]), ()))) for card in col["shown"])
        more = tuple(_card_model(card, tuple(qa_lanes.get(_join(card["ticket"]), ()))) for card in col["more"])
        for card, model in zip((*col["shown"], *col["more"]), (*shown, *more)):
            rows.append(_row_model(card, model))
        columns.append(
            TicketsColumn(
                phase=col["phase"],
                name=col["name"],
                states=tuple(col["states"]),
                count=len(col["cards"]),
                shown=shown,
                more=more,
                empty=_EMPTY.get(col["phase"], f"nothing in {col['phase'].lower()}"),
            )
        )
    shelf_raw = found["shelf"]
    shelf = ShippedShelf(
        total=len(shelf_raw["tiles"]),
        merged=shelf_raw["merged"],
        handed=shelf_raw["handed"],
        newest=tuple(_tile_model(c) for c in shelf_raw["newest"]),
        earlier=tuple(_tile_model(c) for c in shelf_raw["earlier"]),
    )
    threads = [t for t in relay_threads(snapshot) if project in (None, t["ref"]["repo"])]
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
        columns=tuple(columns),
        rows=tuple(rows),
        shelf=shelf,
        log_items=fold_threads(threads),
        total=found["total"],
        projects=tuple(found["projects"]),
        counts=counts,
    )


def _age_html(card: TicketsCard) -> str:
    if card.age_seconds is None:
        return ""
    return _span("mc-tk-age", f"{card.age_prefix}{duration(card.age_seconds)}")


def _qa_html(lanes: tuple[dict, ...]) -> str:
    links = "".join(
        f'<a class="qa-lane-link" href="{_e(href)}">Lane {_e(lane["lane_no"])} · {_e(lane["state"])}</a>'
        for lane in lanes
        if (href := qa_lane_page_href(lane))
    )
    return f'<div class="mc-tk-qa">{links}</div>' if links else ""


def _card_html(card: TicketsCard) -> str:
    cloud = '<span class="mc-tk-cloud">☁ cloud</span>' if card.cloud else ""
    return (
        f'<div class="mc-tk-item" data-card="{_e(card.key)}">'
        f'<a class="mc-tk-card mc-tk-{_e(card.tone)}" href="{_e(card.href)}" data-ticket="{_e(card.key)}">'
        f'<span class="mc-tk-strip" aria-hidden="true">{card.strip}</span>'
        f'<span class="mc-tk-id">{_id_html(card.label, card.pr)}</span>'
        f'<span class="mc-tk-status">{_e(card.status)}</span>{cloud}{_age_html(card)}</a>'
        f'{_qa_html(card.qa_lanes)}</div>'
    )


def _column_html(col: TicketsColumn) -> str:
    head_cls = (
        "mc-tk-head mc-tk-col-muted" if not col.count
        else "mc-tk-head mc-tk-col-stopped" if col.phase == "Stop"
        else "mc-tk-head"
    )
    count_cls = "mc-tk-count mc-tk-stopped" if col.phase == "Stop" and col.count else "mc-tk-count"
    states = _span("mc-tk-col-states", " · ".join(col.states))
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
        f'<div class="{head_cls}"><span class="mc-tk-name">{_e(col.name)}</span>'
        f'<span class="{count_cls}">{col.count}</span></div>{states}{cards}{more}</div>'
    )


def _row_html(row: TicketsRow, hidden: bool) -> str:
    age = duration(row.age_seconds) if row.age_seconds is not None else "—"
    return (
        f'<tr class="mc-tk-row mc-tk-{_e(row.tone)}" data-row="{_e(row.key)}"{" hidden" if hidden else ""}>'
        f'<td class="mc-tk-td-id"><a class="mc-tk-link" href="{_e(row.href)}" data-ticket="{_e(row.key)}">'
        f"{_id_html(row.label, row.pr)}</a></td>"
        f'<td class="mc-tk-td-title">{_e(row.title)}</td>'
        f'<td class="mc-tk-td-where"><span class="mc-tk-dot mc-tk-dot-{_e(row.tone)}" aria-hidden="true"></span>'
        f"<span>{_e(row.where)}</span></td>"
        f'<td class="mc-tk-td-wait mc-tk-wait-{_e(row.wait_tone)}">{_e(row.wait_text)}</td>'
        f'<td class="mc-tk-num mc-tk-td-round">{_e(row.round_text)}</td>'
        f'<td class="mc-tk-num mc-tk-td-age">{_e(age)}</td></tr>'
    )


def _table_html(view: TicketsView) -> str:
    rows = "".join(_row_html(row, i >= TABLE_CAP) for i, row in enumerate(view.rows))
    head = (
        '<th scope="col">ticket</th>'
        '<th scope="col">what it is</th>'
        '<th scope="col">where it is</th>'
        '<th scope="col">waiting on</th>'
        '<th class="mc-tk-num" scope="col">round</th>'
        '<th class="mc-tk-num" scope="col">in this state</th>'
    )
    extra = len(view.rows) - TABLE_CAP
    more = (
        f'<button class="mc-tk-btn mc-tk-tmore" type="button" data-tk-tmore="1">{_num(extra)} more</button>'
        if extra > 0 else ""
    )
    return (
        '<div class="mc-tk-table-pane" data-pane="table">'
        f'<table class="mc-tk-table"><thead><tr>{head}</tr></thead>'
        f"<tbody>{rows or NO_ROWS}</tbody></table>{more}</div>"
    )


def _views_html() -> str:
    buttons = "".join(
        f'<button class="mc-tk-view" type="button" data-tk-view="{view}" '
        f'aria-pressed="{"true" if view == "board" else "false"}">{label}</button>'
        for view, label in VIEWS
    )
    return f'<span class="mc-tk-views" id="mc-tk-views" role="group" aria-label="View">{buttons}</span>'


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
        f'<button class="mc-tk-btn" type="button" aria-pressed="{"true" if name == "open" else "false"}" '
        f'data-tk-state="{name}">{name} {_num(getattr(counts, name))}</button>'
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


def _tile_html(tile: ShippedTile) -> str:
    parts = ([tile.pr] if tile.pr else []) + [f"r{tile.round}"]
    head = " · ".join(parts)
    meta = f"{head} · {duration(tile.ago)} ago" if tile.ago is not None else head
    return (
        f'<a class="mc-tk-tile" href="{_e(tile.href)}" data-ticket="{_e(tile.key)}">'
        f'<span class="mc-tk-sq" aria-hidden="true"></span><b>{_e(tile.label)}</b>'
        f'<span class="mc-tk-tile-meta">{_e(meta)}</span></a>'
    )


def _shipped_html(view: TicketsView) -> str:
    shelf = view.shelf
    if not view.available:
        inner = '<p class="empty">statechart unavailable</p>'
    elif not shelf.total:
        inner = '<p class="empty">nothing shipped</p>'
    else:
        newest = f'<div class="mc-tk-tiles">{"".join(_tile_html(t) for t in shelf.newest)}</div>'
        earlier = ""
        if shelf.earlier:
            earlier_tiles = "".join(_tile_html(t) for t in shelf.earlier)
            earlier = (
                '<details class="mc-tk-earlier" data-earlier="1">'
                f'<summary class="mc-tk-btn">{_num(len(shelf.earlier))} earlier</summary>'
                f'<div class="mc-tk-tiles">{earlier_tiles}</div></details>'
            )
        inner = newest + earlier
    count = (
        f"{_num(shelf.total)} · {_num(shelf.merged)} merged · {_num(shelf.handed)} handed off"
        if view.available else ""
    )
    return _panel(
        "mc-tk-shipped",
        "Shipped",
        f'<div class="mc-tk-shipped-body" id="mc-tk-shipped-body">{inner}</div>',
        count=count,
        extra="mc-tk-panel",
        count_id="mc-tk-shipped-count",
    )


def _log_filters_html() -> str:
    buttons = "".join(
        f'<button class="mc-tk-btn" type="button" aria-pressed="{"true" if key == "all" else "false"}" '
        f'data-tk-log="{key}">{label}</button>'
        for key, label in LOG_FILTERS
    )
    return f'<div class="mc-tk-log-filters" id="mc-tk-log-filters" role="group" aria-label="Log filter">{buttons}</div>'


def _bot_cls(name: object) -> str:
    return f"mc-tk-bot-{name if name in _BOTS else 'other'}"


def _lasting_span(cls: str, lead: str, age: object) -> str:
    if age is None:
        return _span(cls, lead) if lead else ""
    return _span(cls, (f"{lead} " if lead else "") + "for " + duration(age))


def _log_step_html(step: dict) -> str:
    row = step["row"]
    if step["type"] == "verdict":
        age = row.get("age_seconds")
        chip = _chip(row["chip"], _VERDICT.get(row["chip"], "muted")) if row["chip"] else _chip(row["kind"], "muted")
        when = "" if age is None else _span("mc-tk-when", duration(age) + " ago")
        return (
            f'<span class="mc-tk-verdict" title="{_e(row["outcome"])}">{chip}'
            f'{_span("mc-tk-log-out", row["words"] or row["outcome"])}{when}</span>'
        )
    b2b = " mc-tk-b2b" if row["kind"] == "bot_to_bot" else ""
    hop = (
        f'<span class="mc-tk-hop {_bot_cls(row["recipient"])}{b2b}">'
        f'{_span("mc-tk-bot", row["recipient"])}{_span("mc-tk-what", row["action"])}'
        f'{_span("mc-tk-when", duration(row["age_seconds"]) + " ago")}</span>'
    )
    return hop + (_chip("failed", "bad") if row["kind"] == "failed" else "")


def _log_ending_html(at: dict, kind: str | None) -> str:
    if kind == "running":
        row = at["running"]
        return (
            f'<span class="mc-tk-hop mc-tk-hop-live {_bot_cls(row["recipient"])}">'
            f'{_span("mc-tk-bot", row["recipient"])}{_span("mc-tk-what", row["action"])}'
            f'{_span("mc-tk-live-run", "· running " + duration(row["elapsed_seconds"]))}</span>'
        )
    if kind == "stale":
        row = at["running"]
        tone = "warn" if row["job_state"] == "stale" else "bad"
        return (
            f'<span class="mc-tk-log-end">'
            f'<span class="mc-tk-hop {_bot_cls(row["recipient"])}">'
            f'{_span("mc-tk-bot", row["recipient"])}{_span("mc-tk-what", row["action"])}</span>'
            f'{_chip(_stale_cause(row), tone)}'
            f'{_span("mc-tk-when", "no heartbeat for " + duration(row["heartbeat_age_seconds"]))}</span>'
        )
    if kind == "queued":
        row = at["queued"]
        return (
            f'<span class="mc-tk-hop {_bot_cls(row["recipient"])}">'
            f'{_span("mc-tk-bot", row["recipient"])}{_span("mc-tk-what", row["action"])}'
            f'{_span("mc-tk-when", "queued " + duration(row["age_seconds"]))}</span>'
        )
    if kind == "stopped":
        now = at["now"]
        lead = f"in {now['stopped_in']}" if now.get("stopped_in") else ""
        return f'<span class="mc-tk-log-end">{_chip(now["state"], "bad")}{_lasting_span("mc-tk-log-out", lead, now.get("age_seconds"))}</span>'
    if kind == "shipped":
        now = at["now"]
        age = now.get("age_seconds")
        how = "handed off" if now.get("how") == "handed-off" else "merged"
        when = "" if age is None else _span("mc-tk-when", duration(age) + " ago")
        return f'<span class="mc-tk-log-end">{_chip("shipped", "ok")}{_span("mc-tk-log-out", how)}{when}</span>'
    if kind == "waiting":
        now = at["now"]
        lead = f"on {now['waiting_on']}"
        return f'<span class="mc-tk-log-end">{_chip("waiting", "warn")}{_lasting_span("mc-tk-log-out", lead, now.get("age_seconds"))}</span>'
    if kind == "idle":
        now = at["now"]
        lead = f"in {now['state']}"
        return f'<span class="mc-tk-log-end">{_lasting_span("mc-tk-when", lead, now.get("age_seconds"))}</span>'
    return ""


def _log_line_html(line: LogLine) -> str:

    thread = line.thread
    ref = thread["ref"]
    label, pr = _id_parts(ref)
    items = [_log_step_html(step) for step in thread["steps"]]
    end_html = _log_ending_html(thread["at"], line.ending_kind)
    if end_html:
        items.append(end_html)
    hidden = max(len(items) - RELAY_WINDOW, 0)
    more = (
        f'<button class="mc-tk-log-more" type="button" aria-expanded="false" '
        f'data-tk-log-more="{_e(thread["key"])}">+{hidden} earlier</button>'
        if hidden > 0 else ""
    )
    early = "".join(f'<span class="mc-tk-log-early">{item}{_SEP}</span>' for item in items[:hidden])
    steps_html = more + early + _SEP.join(items[hidden:])
    return (
        f'<div class="mc-tk-log-row" data-thread="{_e(thread["key"])}">'
        f'<a class="mc-tk-log-id" href="{_e(ticket_page_href(ref))}" data-ticket="{_e(_key(ref))}">'
        f'{_id_html(label, pr)}</a>'
        f'<span class="mc-tk-log-steps">{steps_html}</span></div>'
    )


def _fold_age_text(min_age: int | None, max_age: int | None) -> str:
    if min_age is None or max_age is None:
        return ""
    lo, hi = duration(min_age), duration(max_age)
    return f"{lo} ago" if lo == hi else f"{lo} to {hi} ago"


def _log_fold_html(fold: LogFold) -> str:

    first = fold.threads[0]
    parts: list[str] = []
    for step in first["steps"]:
        row = step["row"]
        if step["type"] == "handoff":
            parts.append(
                _span("mc-tk-hop", row["action"]) + (_chip("failed", "bad") if row["kind"] == "failed" else "")
            )
        else:
            parts.append(_span("mc-tk-hop", row["words"] or row["outcome"]))

    at = first["at"]
    now = at["now"]
    kind = fold.ending_kind
    chip_html, lead = "", ""
    if kind == "stopped":
        chip_html = _chip(now["state"], "bad")
        lead = f"in {now['stopped_in']}" if now.get("stopped_in") else ""
    elif kind == "shipped":
        chip_html = _chip("shipped", "ok")
        lead = "handed off" if now.get("how") == "handed-off" else "merged"
    elif kind == "waiting":
        chip_html = _chip("waiting", "warn")
        lead = f"on {now['waiting_on']}"
    elif kind == "idle":
        lead = f"in {now['state']}"
    elif kind == "queued":
        chip_html = _chip("queued", "muted")
        lead = at["queued"]["action"]
    elif kind == "stale":
        row = at["running"]
        chip_html = _chip(_stale_cause(row), "warn" if row["job_state"] == "stale" else "bad")
        lead = row["action"]

    age_text = _fold_age_text(fold.min_age, fold.max_age)
    if chip_html or lead or age_text:
        lead_html = _span("mc-tk-log-out", lead) if lead else ""
        age_html = _span("mc-tk-fold-age", (" · " if lead else "") + age_text) if age_text else ""
        parts.append(f'<span class="mc-tk-log-end">{chip_html}{lead_html}{age_html}</span>')

    links = _DOT_SEP.join(
        f'<a class="mc-tk-fold-link" href="{_e(ticket_page_href(t["ref"]))}" data-ticket="{_e(_key(t["ref"]))}">'
        f'{_e(_id_parts(t["ref"])[0])}</a>'
        for t in fold.threads
    )
    return (
        f'<details class="mc-tk-fold" data-fold="{_e(fold.key)}">'
        '<summary class="mc-tk-fold-head">'
        f'<span class="mc-tk-log-id mc-tk-fold-title">{_num(len(fold.threads))} tickets, same path</span>'
        f'<span class="mc-tk-log-steps">{_SEP.join(parts)}</span></summary>'
        f'<div class="mc-tk-fold-list">{links}</div></details>'
    )


def _log_html(view: TicketsView) -> str:
    if not view.log_items:
        inner = '<p class="empty">no handoffs or verdicts yet</p>'
    else:
        rows = "".join(
            _log_fold_html(item) if isinstance(item, LogFold) else _log_line_html(item)
            for item in view.log_items
        )
        inner = f'<div class="mc-tk-log-rows">{rows}</div>'
    return _panel(
        "mc-tk-log",
        "Log",
        f'{_log_filters_html()}<div class="mc-tk-log-body" id="mc-tk-log-body">{inner}</div>',
        count=LOG_SUB,
        extra="mc-tk-panel",
        count_id="mc-tk-log-count",
    )


def merge_rows(snapshot: dict) -> list[dict]:
    return sorted(
        (t for t in snapshot.get("tickets", ()) if t.get("merge_queue")),
        key=lambda t: (t["repo"], t["merge_queue"]["position"]),
    )


def _merge_summary(rows: list[dict]) -> str:
    ages = [t["merge_queue"]["age_seconds"] for t in rows if t["merge_queue"]["age_seconds"] is not None]
    long = sum(t["merge_queue"]["long_wait"] for t in rows)
    return (
        _span("mc-tk-mq-total", len(rows))
        + (_span("mc-tk-mq-oldest", f"oldest {duration(max(ages))}") if ages else "")
        + (_span("mc-tk-mq-long", f"{long} waiting 30m+") if long else "")
    )


def _merge_row(ticket: dict) -> str:
    q = ticket["merge_queue"]
    tone = {"success": "ok", "failure": "bad", "pending": "warn"}.get(q["ci"], "muted")
    title = _span("mc-tk-mq-title", ticket["title"]) if ticket.get("title") else ""
    wait = _span("mc-tk-mq-since", f"for {duration(q['wait_seconds'])}") if q["wait_seconds"] is not None else ""
    failures = _span("mc-tk-mq-failure", f"failed updates · {q['update_failures']}") if q["update_failures"] else ""
    return (
        f'<li class="mc-tk-mq-row{" mc-tk-mq-slow" if q["long_wait"] else ""}">'
        f'<span class="mc-tk-mq-position" aria-label="Position {q["position"]} of {q["size"]}">{q["position"]}</span>'
        f'<a class="mc-tk-mq-ticket" href="{_e(ticket_page_href(ticket))}">'
        f'<span class="mc-tk-link">{_id_html(*_id_parts(ticket))}</span>{title}</a>'
        f'<a class="mc-tk-mq-ci" href="{_e(checks_href(ticket) or ticket_page_href(ticket))}">'
        f'{_chip("CI " + q["ci"], tone)}</a>'
        f'<span class="mc-tk-mq-base">{_e(q["base"])}</span>'
        f'<span class="mc-tk-mq-reason">{_span(None, q["label"])}{wait}{failures}</span>'
        f'{_span("mc-tk-mq-age", duration(q["age_seconds"]))}</li>'
    )


def _merge_list(rows: list[dict]) -> str:
    if not rows:
        return '<p class="empty">No approved tickets in the merge queue.</p>'
    groups = []
    for repo, group in groupby(rows, key=lambda t: t["repo"]):
        items = "".join(_merge_row(ticket) for ticket in group)
        groups.append(
            f'<div class="mc-tk-mq-group"><div class="mc-tk-mq-head"><b>{_e(repo)}</b>'
            '<span>Checks</span><span>Base</span><span>Current step</span><span>Since approval</span></div>'
            f'<ol class="mc-tk-mq-list">{items}</ol></div>'
        )
    return "".join(groups)


def _merge_panel(snapshot: dict) -> str:
    rows = merge_rows(snapshot)
    return (
        f'<details class="panel mc-tk-panel mc-tk-mq" id="merge-queue"{" open" if rows else ""}>'
        '<summary>Merge queue'
        f'<span id="mc-tk-mq-summary">{_merge_summary(rows)}</span></summary>'
        '<p class="mc-tk-mq-note">Oldest approval first in each repo. Ready PRs can move ahead during checks or updates, '
        'or when a PR is on hold.</p>'
        f'<div id="mc-tk-mq-body">{_merge_list(rows)}</div></details>'
    )


def render_main(snapshot: dict) -> str:
    view = view_model(snapshot)
    if not view.available:
        inner = '<p class="empty">statechart unavailable</p>'
    else:
        board_html = "".join(_column_html(col) for col in view.columns)
        inner = f'<div class="mc-tk-board" data-pane="board">{board_html}</div>{_table_html(view)}'
    inner += '<div id="mc-tt" data-pane="tree"></div>'
    count_text = f"{_num(view.open)} open" if view.available else ""
    count_html = (
        f'<span class="mc-tk-open-head"><span id="mc-tk-count">{_e(count_text)}</span>{_views_html()}</span>'
    )
    open_panel = _panel(
        "mc-tk-open",
        "Open tickets",
        f'<div class="mc-tk-body" id="mc-tk-body" data-view="board">{inner}</div>',
        count_html=count_html,
        extra="mc-tk-panel",
    )
    return _filters_html(view) + _merge_panel(snapshot) + open_panel + _shipped_html(view) + _log_html(view)
