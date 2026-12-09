"""#822: the Activity page's Needs attention list says why each ticket waits
on Max and links the comment that explains it, to everyone."""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot
from tests import test_dashboard_activity as activity
from tests import dashboard_test_support as layout
from tests.test_dashboard import NOW, seeded

REPO = "maxharris1/factory"
# why, kind, state, ticket, source, pr, comment id, detail, actions as the snapshot lists them
WAITS = (
    ("awaiting-ok", "paused", "awaiting-ok", "31", "#30", "31", "1001", None, ["ok", "close", "hand-off"]),
    ("plan-size", "paused", "waiting-max", "32", "#32", None, "1002", None, ["close", "approve-plan", "split"]),
    ("question", "paused", "waiting-max", "33", None, "33", "1003", None, ["answer", "close", "hand-off"]),
    ("repeat-stop", "paused", "waiting-max", "34", None, "34", "1004", None, ["close", "hand-off"]),
    ("unsat", "paused", "waiting-max", "35", None, "35", "1005", None, ["another-round", "close", "hand-off"]),
    ("capped", "paused", "capped", "36", None, "36", "1006", None, ["another-round", "close", "hand-off"]),
    ("blocked", "paused", "blocked", "37", None, "37", None, None, ["resume", "close", "hand-off"]),
    ("stuck", "stuck", "stuck", "38", None, "38", "1008", "job-timeout", ["retry", "close", "hand-off"]),
    ("waiting-external", "paused", "waiting-external", "39", None, None, "1009", None, ["close", "hand-off"]),
)
SAYS = {
    "awaiting-ok": "waits for your merge OK",
    "plan-size": "plan is over the size limit",
    "question": "asks you a question",
    "repeat-stop": "review repeated an earlier finding",
    "unsat": "review calls a criterion unsatisfiable",
    "capped": "hit the review round cap",
    "blocked": "blocked",
    "stuck": "stuck: job-timeout",
    "waiting-external": "waits on someone outside the factory",
}
COMMENT = {
    "awaiting-ok": f"https://github.com/{REPO}/issues/31#issuecomment-1001",
    "plan-size": f"https://github.com/{REPO}/issues/32#issuecomment-1002",
    "question": f"https://github.com/{REPO}/issues/33#issuecomment-1003",
    "repeat-stop": f"https://github.com/{REPO}/issues/34#issuecomment-1004",
    "unsat": f"https://github.com/{REPO}/issues/35#issuecomment-1005",
    "capped": f"https://github.com/{REPO}/issues/36#issuecomment-1006",
    "stuck": f"https://github.com/{REPO}/issues/38#issuecomment-1008",
}


def _key(kind: str, ticket: str) -> str:
    return f"{kind}:{REPO}#{ticket}"


KEYS = {why: _key(kind, ticket) for why, kind, _, ticket, *_ in WAITS}


@pytest.fixture(scope="module")
def snapshot(tmp_path_factory) -> dict:
    db, log = seeded(tmp_path_factory.mktemp("attention"))
    snap = copy.deepcopy(collect_snapshot(db, log, now=NOW))
    snap["attention"] = {"count": len(WAITS), "items": [
        {"kind": kind, "repo": REPO, "ticket_id": ticket, "source": source, "pr": pr,
         "detail": f"{state} detail", "state": state,
         "wait": {"why": why, "comment_id": comment_id, "detail": detail}, "actions": actions}
        for why, kind, state, ticket, source, pr, comment_id, detail, actions in WAITS
    ]}
    return snap


def _rows(markup: str) -> dict[str, str]:
    return dict(re.findall(r'<div class="at-row" data-attn="([^"]+)">(.*?)</div>', markup))


def test_each_row_says_why_it_waits_and_links_the_comment_with_no_controls(snapshot: dict) -> None:
    attention = activity._server(snapshot)["attention"]
    rows = _rows(attention)
    for why, key in KEYS.items():
        link = COMMENT.get(why)
        anchor = f'<a href="{link}" rel="noopener noreferrer" target="_blank">comment ↗</a>' if link else ""
        assert f'<span class="at-why"><span>{SAYS[why]}</span>{anchor}</span>' in rows[key], why
    assert "issuecomment" not in rows[KEYS["blocked"]] + rows[KEYS["waiting-external"]]
    assert not re.search(r"<(button|textarea|form)\b", attention)


@layout.needs_node
def test_signed_out_the_script_draws_the_rows_like_the_server(tmp_path: Path, snapshot: dict) -> None:
    assert activity._script(tmp_path, snapshot)["html"]["attention"] == activity._server(snapshot)["attention"]
