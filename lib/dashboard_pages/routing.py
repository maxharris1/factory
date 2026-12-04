from __future__ import annotations

from lib.dashboard_pages.common import _e, _panel, _span
from lib.dashboard_static import read_asset
from lib.role_router import DISPATCHER

CSS = read_asset("css/routing.css")


SCRIPT = read_asset("js/routing.js")

TITLE = "Role routing"
SOURCE_WORDS = {"roles": "roles", "budget_overrides": "budget override", "overlay": "saved pool",
                "inherit": "inherit", "unset": "not set"}
NOTE = ("The first eligible candidate in each list runs. A roles effort above the budget's ceiling is cut to it; "
        "a budget override runs as written. Each runs line is the model and effort a new job gets once the bot's "
        "waiter-<bot>.yml argv is applied; CLI default means the harness picks. A repository line is a project "
        "whose factory.md routing slots, budget or builder change what its job runs, as the poller last read it.")
REPO_WORDS = {"factory-override": "factory.md routing.slots", "factory-fallback": "factory.md fallback",
              "routing.yml": "routing.yml", "overlay": "saved pool"}
UNROUTED = ("A repository whose factory.md has no routing: block, or a factory.md slot naming no model, runs each "
            "waiter's own values: ")


def _value(value: str | None, source: str) -> str:
    if value is None:
        return _span("rt-v default", source)
    return _span("rt-v", value) + _span("rt-src", source)


def _values(found: dict) -> str:
    return f"{_value(found['model'], found['model_source'])} · {_value(found['effort'], found['effort_source'])}"


def _runs(found: dict, flags: list[str], who: str = "") -> str:
    tail = "".join(_span("rt-flag", flag) for flag in flags)
    return f'<div class="rt-runs">{_e(who)}runs {_values(found)}{tail}</div>'


def _flags(cand: dict) -> list[str]:
    effective = cand["effective"]
    flags = [f"waiter {pinned} replaced" for pinned in effective["replaced"].values()]
    if effective["applied"] is False:
        flags.append("routed flags not added by this waiter")
    if "plans_for" in cand:
        harness = cand["harness"]
        flags.append(f"plans for {', '.join(cand['plans_for'])}" if cand["plans_for"]
                     else f"skipped: no build kind builds on {harness}")
    if "reviews_for" in cand:
        flags.append(f"reviews for {', '.join(cand['reviews_for'])}")
    return flags


def _head(cand: dict) -> str:
    head = " · ".join(part for part in (cand["harness"], cand["model"]) if part)
    if cand["effort"] is None:
        return _e(head)
    if cand["configured"] == cand["effort"]:
        return f"{_e(head + ' · ')}{_span('rt-e', cand['effort'])}"
    return f"{_e(head + ' · ')}{_span('rt-e clamped', cand['configured'] + ' → ' + cand['effort'])}"


def _pool(items: list[str]) -> str:
    return f'<ol class="rt-pool">{"".join(items)}</ol>'


def _plan_line(entry: dict) -> str:
    repo = f"{entry['repo']} · " if "repo" in entry else ""
    if entry["builder"] is None:
        return f"{repo}{entry['build']} falls back to factory.md's builder; its plan pick is not shown"
    return f"{repo}{entry['build']} builds on {entry['builder']}, with no plan candidate on it: the build pick plans"


def _unreviewed_line(entry: dict) -> str:
    return (f"{entry['repo']} · {entry['build']} builds on {entry['builder']}, "
            "with no review candidate outside its family")


def _repo_source(entry: dict) -> str:
    budget = f" at factory.md budget {entry['budget']}" if entry["budget"] else ""
    return f"{entry['repo']} · {REPO_WORDS[entry['source']]}{budget}: "


def _repo(entry: dict) -> str:
    head = f"{_e(_repo_source(entry))}{_head(entry)}"
    return f'<div class="rt-repo">{head}{_runs(entry["effective"], _flags(entry))}</div>'


def _dispatched(row: dict) -> str:
    if row["candidates"]:
        items = [f"<li>{_head(cand)}{_runs(cand['effective'], _flags(cand))}</li>" for cand in row["candidates"]]
        pool = _pool(items)
    else:
        side = "reviewer" if row["role"] == "review" else "builder"
        pool = _span("muted", f"falls back to factory.md {side}: its model, else the waiter's")
    plans = "".join(f'<div class="rt-plans">{_e(_plan_line(entry))}</div>'
                    for entry in row.get("plans", []) if entry["rank"] is None)
    plans += "".join(f'<div class="rt-plans">{_e(_unreviewed_line(entry))}</div>'
                     for entry in row.get("unreviewed", []))
    return pool + plans + "".join(_repo(entry) for entry in row.get("repos", []))


def _qa(row: dict, unapplied: str) -> str:
    if not row["runners"]:
        return _span("muted", "no repository's factory.md names a qa runner")
    return "".join(_runs(runner, [unapplied], f"{runner['repo']} · {runner['runner']}: ")
                   for runner in row["runners"])


def _launched(row: dict) -> str:
    if row["launch"] == DISPATCHER:
        return _dispatched(row)
    pool = _pool([f"<li>{_head(cand)}</li>" for cand in row["candidates"]])
    if row["launch"] is None:
        return pool + _span("muted", "no factory launcher")
    unapplied = "saved pool not applied" if row["source"] == "overlay" else "routing.yml not applied"
    if "runners" in row:
        return pool + _qa(row, unapplied)
    return pool + _runs(row["runs"], [unapplied])


def _role_row(row: dict) -> str:
    return (f'<tr><th scope="row">{_e(row["role"])}</th>'
            f'<td>{_e(SOURCE_WORDS[row["source"]])}</td><td>{_launched(row)}</td></tr>')


def _waiters(waiters: dict) -> str:
    missing = [bot for bot, state in waiters.items() if state == "missing"]
    opaque = [bot for bot, state in waiters.items() if state == "opaque"]
    said = []
    if missing:
        said.append(f"waiter-<bot>.yml not read for {', '.join(missing)}; their unrouted values show unknown")
    if opaque:
        whose = "their" if len(opaque) > 1 else "its"
        said.append(f"waiter-<bot>.yml not interpreted for {', '.join(opaque)}; {whose} values show unknown")
    return "".join(f'<p class="rt-waiters">{_e(line)}</p>' for line in said)


def _unrouted(unrouted: list[dict]) -> str:
    if not unrouted:
        return ""
    entries = "; ".join(f"<span>{_e(entry['harness'])}: {_values(entry)}</span>" for entry in unrouted)
    return f'<p class="rt-unrouted">{_e(UNROUTED)}{entries}</p>'


def _routing(snapshot: dict) -> str:
    matrix = snapshot["routing"]
    if matrix["state"] == "missing":
        return _panel("routing", TITLE, '<p class="empty">config/routing.yml not found</p>')
    if matrix["state"] == "invalid":
        errors = "".join(f"<li>{_e(error)}</li>" for error in matrix["errors"])
        return _panel("routing", TITLE,
                      f'<p class="empty">config/routing.yml is invalid:</p><ul class="rt-errors">{errors}</ul>')
    head = "".join(f"<th>{name}</th>" for name in ("role", "source", "preference order"))
    rows = "".join(_role_row(row) for row in matrix["roles"])
    inner = (
        f'<div class="rt-scroll"><table class="rt-table"><thead><tr>{head}</tr></thead>'
        f"<tbody>{rows}</tbody></table></div>"
        f"{_waiters(matrix['waiters'])}"
        f"{_unrouted(matrix['unrouted'])}"
        f'<p class="rt-note">{_e(NOTE)}</p>'
    )
    return _panel("routing", TITLE, inner, count=f"{matrix['budget']} budget · effort up to {matrix['ceiling']}")
