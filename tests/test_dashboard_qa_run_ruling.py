from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from lib import qa_run_detail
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
     "          return {text: box.textContent, html: box.html(), buttons}; })(),\n"
     "        clock: nowMs,\n"),
    ("  const t = {fn, ms}; held.push(t);", "  const t = {fn, ms, due: nowMs + ms}; held.push(t);"),
    ("    } else if (kind === 'record') {",
     "    } else if (kind === 'tick') {\n"
     "      nowMs += arg * 1000;\n"
     "      for (let due; (due = held.filter(t => t.due <= nowMs)).length;) {\n"
     "        due.forEach(t => { held.splice(held.indexOf(t), 1); t.fn(); });\n"
     "        await new Promise(resolve => realSetTimeout(resolve, 20));\n"
     "      }\n"
     "    } else if (kind === 'record') {"),
])
RULE_PATH = f"/api/qa/runs/{RUN_ID}/ruling"
DETAIL_PATH = f"/api/qa/runs/{RUN_ID}"
QUEUED = {"status": 202, "body": {"queued": True, "id": "req-1"}}
QUEUED_AGAIN = {"status": 202, "body": {"queued": True, "id": "req-2"}}
REASON = "line one\nline two"
RULED_AT = 1_800_000_000
RULED = {**SHOWN, "ruling": "wrong", "ruled_by": "qa-approver", "ruled_at": RULED_AT, "ruling_reason": REASON,
         "ruling_request": "req-1"}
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


TICK = ["tick", 5]
SENT_AT = 1_800_000_003  # the harness clock when the 202 lands


def _waiting(strip: dict) -> bool:
    return "Waiting for the factory to record it." in strip["rule"]["text"]


@needs_node
def test_sent_ruling_rereads_every_5s_until_recorded(tmp_path: Path) -> None:
    *_, sent, once, recorded, later = _ruled(tmp_path, (*WRONG, TICK, TICK, TICK), detail=[SHOWN, SHOWN, RULED])
    assert _enabled(sent) == [False, False] and sent["rereads"] == 1 and _rereads(sent) == 0
    assert _enabled(once) == [False, False] and once["rereads"] == 1 and _rereads(once) == 1
    clock = time.strftime("%H:%M:%S", time.localtime(RULED_AT))
    assert recorded["rule"]["text"].startswith(f"Ruled wrong by qa-approver at {clock}{REASON}")
    assert "Waiting for the factory" not in recorded["rule"]["text"]
    assert _enabled(recorded) == [True, True] and recorded["rereads"] == 0
    assert _rereads(later) == _rereads(recorded) == 2


@needs_node
def test_sent_ruling_stops_rereading_two_minutes_after_the_202(tmp_path: Path) -> None:
    strips = _ruled(tmp_path, (*WRONG, *[TICK] * 26))[3:]
    waited = [s for s in strips if s["clock"] < (SENT_AT + 120) * 1000]
    after = [s for s in strips if s["clock"] >= (SENT_AT + 120) * 1000]
    assert all(_enabled(s) == [False, False] for s in waited)
    assert all(_enabled(s) == [True, True] and s["rereads"] == 0 and _waiting(s) for s in after)
    assert _rereads(waited[-1]) == _rereads(after[-1]) == 23


@needs_node
def test_a_slow_reread_does_not_stretch_the_two_minutes(tmp_path: Path) -> None:
    slow = {"status": 200, "body": SHOWN, "defer": True}
    cycle = (["tick", 5], ["tick", 1], ["release", {}])
    api = {"/api/session": QA_SESSION, DETAIL_PATH: [{"status": 200, "body": SHOWN}, slow], RULE_PATH: QUEUED}
    strips = _qa_cell(tmp_path, api, then=(*WRONG, *cycle * 22), harness=RULE_HARNESS, ticket=HELD)[3:]
    after = [s for s in strips if s["clock"] >= (SENT_AT + 120) * 1000]
    assert after and after[0]["clock"] == (SENT_AT + 120) * 1000
    assert all(_enabled(s) == [True, True] and s["rereads"] == 0 for s in after)
    assert _rereads(after[0]) == _rereads(after[-1]) == 20
    assert all(_enabled(s) == [False, False] for s in strips if s["clock"] < (SENT_AT + 120) * 1000)


def _wrong(reason: str) -> tuple:
    return (_click("Wrong…"), ["fill", {"cls": "qa-rule-box", "text": reason}], ["click", {"cls": "qa-rule-send"}])


@needs_node
def test_an_earlier_ruling_landing_does_not_end_the_wait_for_a_new_one(tmp_path: Path) -> None:
    first = {**RULED, "ruling_reason": "earlier reason"}
    second = {**RULED, "ruled_at": RULED_AT + 60, "ruling_reason": "different reason", "ruling_request": "req-2"}
    strips = _ruled(tmp_path, (*_wrong("earlier reason"), *[TICK] * 24, *_wrong("different reason"), TICK, TICK),
                    ruling=[QUEUED, QUEUED_AGAIN], detail=[*[SHOWN] * 24, first, second])
    gave_up, resent, landed_first, landed_second = strips[27], strips[30], strips[31], strips[32]
    assert _enabled(gave_up) == [True, True]
    assert _enabled(resent) == [False, False]
    assert _enabled(landed_first) == [False, False] and landed_first["rereads"] == 1 and _waiting(landed_first)
    assert _enabled(landed_second) == [True, True] and landed_second["rereads"] == 0
    assert "different reason" in landed_second["rule"]["text"] and "earlier reason" not in landed_second["rule"]["text"]


@needs_node
@pytest.mark.parametrize("lost,said", [
    ({"status": 401, "body": {"error": "no-session"}}, "Your GitHub sign-in has ended."),
    ({"status": 403, "body": {"error": "not-approver"}}, "Only the factory's approver can act from the dashboard."),
], ids=["signed out", "not the approver"])
def test_losing_access_while_waiting_takes_both_rows_away_and_stops(tmp_path: Path, lost: dict, said: str) -> None:
    detail = [{"status": 200, "body": SHOWN}, lost]
    api = {"/api/session": QA_SESSION, DETAIL_PATH: detail, RULE_PATH: QUEUED}
    *_, ended, later = _qa_cell(tmp_path, api, then=(*WRONG, TICK, TICK), harness=RULE_HARNESS, ticket=HELD)
    for strip in (ended, later):
        assert strip["sign"] is None and strip["rule"] is None and strip["rereads"] == 0
        assert said in strip["view"] and "Did QA call this run correctly?" not in strip["view"]
    assert _rereads(later) == _rereads(ended) == 1


@needs_node
def test_the_same_ruling_sent_again_waits_for_its_own_submission(tmp_path: Path) -> None:
    first = {**RULED, "ruling": "right", "ruling_reason": None, "ruled_at": RULED_AT + 121}
    second = {**first, "ruled_at": RULED_AT + 128, "ruling_request": "req-2"}
    strips = _ruled(tmp_path, (_click("Right"), *[TICK] * 24, _click("Right"), TICK, TICK),
                    ruling=[QUEUED, QUEUED_AGAIN], detail=[*[SHOWN] * 24, first, second])
    gave_up, resent, landed_first, landed_second = strips[25], strips[26], strips[27], strips[28]
    assert _enabled(gave_up) == [True, True]
    assert _enabled(resent) == [False, False]
    assert _enabled(landed_first) == [False, False] and landed_first["rereads"] == 1 and _waiting(landed_first)
    assert _enabled(landed_second) == [True, True] and landed_second["rereads"] == 0
    clock = time.strftime("%H:%M:%S", time.localtime(RULED_AT + 128))
    assert landed_second["rule"]["text"].startswith(f"Ruled right by qa-approver at {clock}")


@needs_node
@pytest.mark.parametrize("reason", ["x" * 301, "see /home/qa-approver/notes/draft.txt for the lost draft"],
                         ids=["clipped", "hidden path"])
def test_a_ruling_whose_reason_reads_back_changed_still_ends_the_wait(tmp_path: Path, reason: str) -> None:
    shown = qa_run_detail._scrub(reason, qa_run_detail.RULING_REASON_LIMIT)
    assert shown != reason
    *_, sent, recorded = _ruled(tmp_path, (*_wrong(reason), TICK), detail=[SHOWN, {**RULED, "ruling_reason": shown}])
    assert _enabled(sent) == [False, False]
    assert _enabled(recorded) == [True, True] and recorded["rereads"] == 0 and not _waiting(recorded)
    assert recorded["rule"]["text"].startswith("Ruled wrong by qa-approver")


@needs_node
@pytest.mark.parametrize("lost,said", [
    ({"status": 401, "body": {"error": "no-session"}}, "Your GitHub sign-in has ended."),
    ({"status": 403, "body": {"error": "not-approver"}}, "Only the factory's approver can act from the dashboard."),
], ids=["signed out", "not the approver"])
def test_losing_access_on_a_reread_that_outlives_the_wait_takes_both_rows_away(
        tmp_path: Path, lost: dict, said: str) -> None:
    detail = [*[{"status": 200, "body": SHOWN}] * 23, {**lost, "defer": True}]
    api = {"/api/session": QA_SESSION, DETAIL_PATH: detail, RULE_PATH: QUEUED}
    strips = _qa_cell(tmp_path, api, then=(_click("Right"), *[TICK] * 24, ["release", {}]),
                      harness=RULE_HARNESS, ticket=HELD)
    expired, ended = strips[-2], strips[-1]
    assert _rereads(expired) == 23 and _enabled(expired) == [True, True]
    assert ended["sign"] is None and ended["rule"] is None and ended["rereads"] == 0
    assert said in ended["view"] and "Did QA call this run correctly?" not in ended["view"]


@needs_node
def test_a_not_approver_ruling_then_try_again_gives_the_buttons_back(tmp_path: Path) -> None:
    denied = {"status": 403, "body": {"error": "not-approver"}}
    *_, refused, again = _ruled(tmp_path, (_click("Right"), _click("Try again")), ruling=denied)
    assert refused["rule"] is None and "Only the factory's approver can act from the dashboard." in refused["view"]
    assert _enabled(again) == [True, True] and "Waiting for the factory" not in again["rule"]["text"]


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

