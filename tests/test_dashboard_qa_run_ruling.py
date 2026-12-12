from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from tests.dashboard_test_support import needs_node
from tests.test_dashboard_qa_run import QA_SESSION, RUN_ID, SUMMARY_SESSIONS, _qa_cell
from tests.test_dashboard_qa_run_actions import HELD, SHOWN, SIGN_HARNESS, _click
from tests.test_dashboard_story import _patched

RULE_HARNESS = _patched(SIGN_HARNESS, [
    ("    if (path === '/api/act') (global.posts = global.posts || []).push({method: opts.method,",
     "    if (path === '/api/act' || path.endsWith('/ruling')) (global.posts = global.posts || []).push({path,"
     " method: opts.method,"),
    ("        posts: (global.posts || []).slice(),\n",
     "        posts: (global.posts || []).slice(),\n"
     "        rule: (function () { const box = pick({cls: 'qa-rule'}); if (!box) return null;\n"
     "          const buttons = []; (function walk(n) { if (n.tagName === 'button') buttons.push([n.textContent, !!n.disabled]);"
     " n.children.forEach(walk); })(box);\n"
     "          return {text: box.textContent, html: box.html(), buttons}; })(),\n"),
])
RULE_PATH = f"/api/qa/runs/{RUN_ID}/ruling"
DETAIL_PATH = f"/api/qa/runs/{RUN_ID}"
QUEUED = {"status": 202, "body": {"queued": True}}
REASON = "line one\nline two"
RULED_AT = 1_800_000_000
RULED = {**SHOWN, "ruling": "wrong", "ruled_by": "qa-approver", "ruled_at": RULED_AT, "ruling_reason": REASON}
WRONG = (_click("Wrong…"), ["fill", {"cls": "qa-rule-box", "text": REASON}], ["click", {"cls": "qa-rule-send"}])
CLOCK = r"\d\d:\d\d:\d\d"


def _ruled(tmp_path: Path, then: tuple, ruling: dict = QUEUED, detail: dict | list = SHOWN, ticket: dict = HELD,
           session: dict = QA_SESSION) -> list[dict]:
    details = [{"status": 200, "body": d} for d in (detail if isinstance(detail, list) else [detail])]
    return _qa_cell(tmp_path, {"/api/session": session, DETAIL_PATH: details, RULE_PATH: ruling},
                    then=then, harness=RULE_HARNESS, ticket=ticket)


def _rereads(strip: dict) -> int:
    return strip["asks"].count(DETAIL_PATH) - 1


def _enabled(strip: dict) -> list[bool]:
    return [not disabled for _, disabled in strip["rule"]["buttons"]]


@needs_node
def test_wrong_sends_two_lines_and_waits_for_the_factory(tmp_path: Path) -> None:
    first, opened, typed, sent = _ruled(tmp_path, WRONG)
    assert first["sign"]["after"] == "qa-says" and "Waiting on you." in first["sign"]["text"]
    assert [b[0] for b in first["sign"]["buttons"]] == ["Merge OK", "Request changes…", "Re-run QA"]
    assert first["view"].index("Re-run QA") < first["view"].index("Did QA call this run correctly?")
    assert first["rule"]["buttons"] == [["Right", False], ["Wrong…", False]]
    assert opened["rule"]["buttons"][-1] == ["Send", True] and typed["rule"]["buttons"][-1] == ["Send", False]
    assert [p["path"] for p in sent["posts"]] == [RULE_PATH]
    assert re.search(rf"Wrong, sent {CLOCK}\. Waiting for the factory to record it\.", sent["rule"]["text"])


@needs_node
@pytest.mark.parametrize("clicks,body", [
    ((_click("Right"),), {"ruling": "right", "reason": ""}),
    (WRONG, {"ruling": "wrong", "reason": REASON}),
])
def test_ruling_post_body_path_and_csrf(tmp_path: Path, clicks: tuple, body: dict) -> None:
    *_, sent = _ruled(tmp_path, clicks)
    assert sent["posts"] == [{"path": RULE_PATH, "method": "POST", "csrf": "x", "body": body}]


@needs_node
def test_sent_ruling_rereads_every_5s_until_recorded(tmp_path: Path) -> None:
    *_, sent, once, recorded, later = _ruled(tmp_path, (*WRONG, ["poll", {}], ["poll", {}], ["poll", {}]),
                                             detail=[SHOWN, SHOWN, RULED])
    assert _enabled(sent) == [False, False] and sent["rereads"] == 1 and _rereads(sent) == 0
    assert _enabled(once) == [False, False] and once["rereads"] == 1 and _rereads(once) == 1
    clock = time.strftime("%H:%M:%S", time.localtime(RULED_AT))
    assert recorded["rule"]["text"].startswith(f"Ruled wrong by qa-approver at {clock}{REASON}")
    assert "Waiting for the factory" not in recorded["rule"]["text"]
    assert _enabled(recorded) == [True, True] and recorded["rereads"] == 0
    assert _rereads(later) == _rereads(recorded) == 2


@needs_node
def test_sent_ruling_gives_up_after_two_minutes(tmp_path: Path) -> None:
    *_, last, after = _ruled(tmp_path, (*WRONG, *[["poll", {}]] * 25))
    assert _rereads(last) == _rereads(after) == 24 and last["rereads"] == 0
    assert _enabled(last) == [True, True]
    assert "Waiting for the factory to record it." in last["rule"]["text"]


@needs_node
@pytest.mark.parametrize("error,said", [
    ("not-reported", "This run has not reported yet."),
    ("odd", "The server refused the ruling (odd)."),
])
def test_refused_ruling_gives_the_buttons_back_with_the_reason(tmp_path: Path, error: str, said: str) -> None:
    _, refused = _ruled(tmp_path, (_click("Right"),), ruling={"status": 409, "body": {"error": error}})
    assert f'<p class="qa-out bad">{said}</p>' in refused["rule"]["html"]
    assert _enabled(refused) == [True, True] and refused["rereads"] == 0


@needs_node
def test_ruling_row_on_an_old_unheld_run(tmp_path: Path) -> None:
    old = {**SHOWN, "finished_at": time.time() - 30 * 86400}
    (strip,) = _ruled(tmp_path, (), detail=old, ticket={"state": "merged", "actions": []})
    assert strip["sign"] is None and strip["rule"]["buttons"] == [["Right", False], ["Wrong…", False]]


@needs_node
@pytest.mark.parametrize("session,detail", [
    *[(s, SHOWN) for s in SUMMARY_SESSIONS.values()],
    (QA_SESSION, {"status": 403, "body": {"error": "not-approver"}}),
], ids=[*SUMMARY_SESSIONS.keys(), "not the approver"])
def test_no_rows_without_an_approver_session(tmp_path: Path, session: dict, detail: dict) -> None:
    api = {"/api/session": session, DETAIL_PATH: detail if "status" in detail else {"status": 200, "body": detail}}
    (strip,) = _qa_cell(tmp_path, api, harness=RULE_HARNESS, ticket=HELD)
    assert strip["sign"] is None and strip["rule"] is None and strip["posts"] == []
    assert "Did QA call this run correctly?" not in strip["view"]


@needs_node
def test_a_signed_out_ruling_takes_both_rows_away(tmp_path: Path) -> None:
    _, ended = _ruled(tmp_path, (_click("Right"),), ruling={"status": 401, "body": {"error": "no-session"}})
    assert ended["sign"] is None and ended["rule"] is None
    assert "Your GitHub sign-in has ended." in ended["view"]

