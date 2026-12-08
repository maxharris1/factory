from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot
from lib.dashboard_page import render_static_assets
from lib.max_actions import ACTIONS, Wait, applicable
from tests import dashboard_test_support as support
from tests.test_dashboard import NOW, seeded
from tests.test_dashboard_inbox import INBOX_HARNESS, NOTE_BAR, SESSION
from tests.test_dashboard_http import (  # noqa: F401
    MAX_TOKEN,
    actions_site,
    fake_github,
    serve_actions,
    site,
)

REPO = "maxharris1/factory"
HEAD = "a" * 40
VISUAL = {"repo": REPO, "ticket_id": "42", "pr": "42", "source": "#42", "state": "awaiting-ok",
          "wait": {"why": "visual-qa-review", "comment_id": "55", "detail": None},
          "actions": applicable(Wait("visual-qa-review", "55"), hand_off=True)}
QUESTION = {"repo": REPO, "ticket_id": "43", "pr": None, "source": "#43", "state": "waiting-max",
            "wait": {"why": "question", "comment_id": "77", "detail": None},
            "actions": applicable(Wait("question", "77"), hand_off=True)}
HEAD_BOUND = [name for name in VISUAL["actions"] if ACTIONS[name].head_bound]
SETTLE = ["settle", None]
SEND_NOW = ["button", "Send now"]


def _pick(row: dict) -> list:
    return ["click", {"attr": {"data-key": f"{row['repo']}#{row['ticket_id']}"}}]


def _snapshot(tmp_path: Path, rows: list[dict]) -> dict:
    db, log = seeded(tmp_path / "db")
    snap = copy.deepcopy(collect_snapshot(db, log, now=NOW))
    return _with(snap, rows)


def _with(snap: dict, rows: list[dict]) -> dict:
    return {**snap, "tickets": rows, "attention": {"count": len(rows), "items": [
        {**row, "kind": "paused", "detail": f"{row['state']} detail"} for row in rows]}}


def _drive(tmp_path: Path, snap: dict, steps: list, api: dict) -> list[dict]:
    script = render_static_assets(snap)["app.js"]
    out = support.run_harness(tmp_path, INBOX_HARNESS, script, snap, "inbox", ["in-list", "in-card", "in-toast"],
                              [SETTLE, *steps, SETTLE], evals=SESSION | api)
    return out["posts"]


def _act_status(site_dir: Path, snap: dict) -> None:
    (site_dir / "status.json").write_text(json.dumps({"schema": snap["schema"], "tickets": snap["tickets"]}),
                                          encoding="utf-8")


@support.needs_node
@pytest.mark.parametrize("action", HEAD_BOUND)
def test_every_head_bound_action_posts_the_head_it_read_and_the_server_takes_it(
    tmp_path: Path, action: str, serve_actions, fake_github, actions_site: Path,  # noqa: F811
) -> None:
    snap = _snapshot(tmp_path, [VISUAL])
    posts = _drive(tmp_path / "run", snap, [
        _pick(VISUAL), SETTLE,
        ["focus", NOTE_BAR], ["type", "Looks right on this head."], ["press", ["data-act", action]], SETTLE,
        SEND_NOW,
    ], {"/api/head": {"status": 200, "body": {"head": HEAD}},
        "/api/act": {"status": 201, "body": {"url": f"https://github.com/{REPO}/pull/42"}}})
    assert [post["url"] for post in posts] == ["/api/head", "/api/act"]
    body = posts[1]["body"]
    assert (body["action"], body["head"]) == (action, HEAD)

    _act_status(actions_site, snap)
    fake_github.heads[(REPO, 42)] = HEAD
    client = serve_actions(audit=tmp_path / "audit.jsonl")
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    assert client.post("/api/head", posts[0]["body"]) == (200, {"head": HEAD})
    assert client.post("/api/act", body)[0] == 201


@support.needs_node
def test_an_answer_stays_bound_to_the_question_it_was_opened_for(
    tmp_path: Path, serve_actions, fake_github, actions_site: Path,  # noqa: F811
) -> None:
    snap = _snapshot(tmp_path, [QUESTION])
    later = {**QUESTION, "wait": {**QUESTION["wait"], "comment_id": "78"}}
    polled = {**_with(snap, [later]), "generated_at_epoch": snap["generated_at_epoch"] + 2}
    posts = _drive(tmp_path / "run", snap, [
        _pick(QUESTION), SETTLE,
        ["focus", NOTE_BAR], ["type", "Yes, use OAuth"], ["press", ["data-act", "answer"]], SETTLE,
        SEND_NOW, ["poll", polled], ["release", None],
    ], {"/api/act": {"status": 409, "body": {"error": "already-answered"}, "hold": True}})
    assert [post["url"] for post in posts] == ["/api/act"]
    body = posts[0]["body"]
    assert (body["words"], body["expect_comment_id"]) == ("Yes, use OAuth", "77")

    _act_status(actions_site, _with(snap, [later]))
    client = serve_actions(audit=tmp_path / "audit.jsonl")
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    assert client.post("/api/act", body) == (409, {"error": "already-answered"})
