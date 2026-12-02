from __future__ import annotations

import json
from typing import NamedTuple

from lib import heal
from lib.dashboard_pages.common import _e, _panel, _span
from lib.dashboard_pages.machine import _plural, head
from lib.dashboard_pages.system import _project_line
from lib.dashboard_static import read_asset

SELF_HEAL = (f"every {heal.PASS_SECONDS // 60} minutes; at most {heal.MAX_ATTEMPTS} restarts of a component "
             f"in {heal.WINDOW_SECONDS // 60} minutes; never overrides an operator's stop")
ROUTING_EDITOR = "health.html#routing-editor"
ACCOUNTS_NOTE = "each one belongs on every device that runs its harness"
RULES_COUNT = "read-only · set in code and in each project's factory.md"

CSS = read_asset("css/accounts.css")
SCRIPT = read_asset("js/accounts.js").replace("__MC_ACCOUNTS__", json.dumps({
    "selfHeal": SELF_HEAL,
    "note": ACCOUNTS_NOTE,
    "rules": RULES_COUNT,
}, separators=(",", ":")).replace("<", "\\u003c"))


class Rule(NamedTuple):
    key: str
    text: str


class Rules(NamedTuple):
    known: bool
    rows: tuple[Rule, ...]
    projects: tuple[tuple[str, str, str], ...]


def rules_model(snapshot: dict) -> Rules:
    rules = snapshot.get("rules") or []
    return Rules(
        known=bool(rules),
        rows=(*(Rule(row["key"], row["text"]) for row in rules), Rule("self-heal", SELF_HEAL)),
        projects=tuple((p["repo"], p["tracker"], _project_line(p)) for p in snapshot.get("projects") or []),
    )


def rules_panel(rules: Rules) -> str:
    inner = "" if rules.known else '<p class="empty">rules unavailable</p>'
    inner += '<ul class="mc-a-rules">' + "".join(
        f'<li class="mc-a-rule">{_span("mc-a-k", rule.key)}{_span("mc-a-v", rule.text)}</li>' for rule in rules.rows
    ) + '</ul><div class="sys-sub">projects</div>'
    if rules.projects:
        inner += '<ul class="feed">' + "".join(
            f'<li>{_span("ticket", repo)}{_span("what", tracker)}{_span("sys-proj", line)}</li>'
            for repo, tracker, line in rules.projects
        ) + "</ul>"
    else:
        inner += '<p class="empty">no projects loaded</p>'
    return _panel("rules", "Rules and limits", inner, count=RULES_COUNT)


def main(snapshot: dict) -> str:
    count = f"{_plural(len(snapshot.get('accounts') or []), 'account')} · {ACCOUNTS_NOTE}"
    link = f'<a class="mc-a-link" href="{_e(ROUTING_EDITOR)}">Open the routing editor →</a>'
    return (
        head("accounts.html")
        + _panel("mc-accounts", "Accounts", "", count=count)
        + _panel("routing", "Routing: which model does which job", link)
        + rules_panel(rules_model(snapshot))
    )
