from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot, tickets_json
from tests.dashboard_test_support import _run, needs_node
from tests.test_dashboard_qa_run import (
    GRADED,
    HARNESS,
    QA_SESSION,
    RUN_ID,
    SIGN_IN,
    SIGN_OUT_AND_IN,
    SUMMARY_SESSIONS,
    _qa_cell,
)
from tests.test_dashboard_story import _patched
from tests.test_dashboard_ticket_records import NOW, QA_TICKET, _qa_db
from tests.test_dashboard_ticket_view import HASH, QA_RUN

HEAD, NEW_HEAD = "7a" * 20, "7b" * 20
SHOWN = {**GRADED, "head_parts": [HEAD[:20], HEAD[20:]], "head_sha_short": HEAD[:12]}
HELD = {"state": "awaiting-ok", "wait": {"why": "visual-qa-review"}, "actions": ["ok", "request-changes", "rerun-qa"]}
POSTED = {"status": 201, "body": {"url": "https://github.com/maxharris1/cleffy/pull/40#issuecomment-1"}}
SIGN_HARNESS = _patched(HARNESS, [
    ("        proof: ids['qa-proof']",
     "        sign: (function () { const box = pick({cls: 'qa-sign'}); if (!box) return null;\n"
     "          const buttons = []; (function walk(n) { if (n.tagName === 'button') buttons.push([n.textContent, n.className, !!n.disabled]);"
     " n.children.forEach(walk); })(box);\n"
     "          const kids = box.parentNode.children;\n"
     "          return {text: box.textContent, html: box.html(), buttons, after: kids[kids.indexOf(box) - 1].className}; })(),\n"
     "        band: (function () { const sec = pick({attr: {'data-sec': 'next'}}); if (!sec) return null;\n"
     "          const buttons = []; (function walk(n) { if (n.className.split(' ').includes('tb-controls')) return;"
     " if (n.tagName === 'button') buttons.push([n.attrs['data-band-act'] || n.textContent, !!n.disabled]);"
     " n.children.forEach(walk); })(sec);\n"
     "          return {hidden: !!sec.hidden, text: sec.textContent, buttons}; })(),\n"
     "        ask: (function () { const box = pick({cls: 'qa-ask-box'});"
     " return box ? {value: box.value, send: !!pick({button: 'Send', cls: 'qa-act'}).disabled} : null; })(),\n"
     "        note: (function () { const n = pick({cls: 'qa-note'}); return n ? n.textContent : null; })(),\n"
     "        noteInput: !!pick({cls: 'qa-note-in'}),\n"
     "        focused: !!document.activeElement && document.activeElement.className,\n"
     "        posts: (global.posts || []).slice(),\n"
     "        proof: ids['qa-proof']"),
    ("    } else if (kind === 'record') {",
     "    } else if (kind === 'fill') {\n"
     "      const node = pick(arg);\n"
     "      if (!node) throw new Error('nothing to fill: ' + JSON.stringify(arg));\n"
     "      node.focus();\n"
     "      node.value = arg.text;\n"
     "      fire(node, 'input');\n"
     "    } else if (kind === 'record') {"),
    ("    return Promise.resolve({ok: answer.status >= 200 && answer.status < 300, status: answer.status,"
     " json: () => Promise.resolve(answer.body)});\n",
     "    const res = {ok: answer.status >= 200 && answer.status < 300, status: answer.status,"
     " json: () => Promise.resolve(answer.body)};\n"
     "    if (answer.defer) return new Promise(r => (global.deferred = global.deferred || []).push(() => r(res)));\n"
     "    return Promise.resolve(res);\n"),
    ("    } else if (kind === 'record') {",
     "    } else if (kind === 'release') {\n"
     "      (global.deferred || []).splice(0).forEach(fn => fn());\n"
     "      await new Promise(resolve => realSetTimeout(resolve, 20));\n"
     "    } else if (kind === 'record') {"),
    ("    if (path === '/api/settings')",
     "    if (path === '/api/act') (global.posts = global.posts || []).push({method: opts.method,"
     " csrf: opts.headers['X-Factory-CSRF'], body: JSON.parse(opts.body)});\n"
     "    if (path === '/api/settings')"),
])
BUTTONS = ["Merge OK", "Request changes…", "Re-run QA"]


def _held(tmp_path: Path, then: tuple = (), act: object = POSTED, ticket: dict = HELD, detail: dict = SHOWN,
          session: dict = QA_SESSION, polls: int = 0, api: dict | None = None, **cell) -> list[dict]:
    return _qa_cell(tmp_path, {"/api/session": session, f"/api/qa/runs/{RUN_ID}": {"status": 200, "body": detail},
                               "/api/act": act, **(api or {})}, polls=polls, then=then, harness=SIGN_HARNESS,
                    ticket=ticket, **cell)


def _click(button: str) -> list:
    cls = "qa-drop" if button == "Remove" else "qa-act"
    return ["click", {"button": button, "cls": cls}]


def _note(text: str) -> list:
    return ["fill", {"cls": "qa-note-in", "text": text}]


@needs_node
def test_sign_off_row_follows_the_verdict_with_the_three_qa_actions(tmp_path: Path) -> None:
    (strip,) = _held(tmp_path)
    sign = strip["sign"]
    assert sign["after"] == "qa-says"
    assert '<span class="qa-wait">Waiting on you.</span>' in sign["html"]
    assert f"Your answer is tied to head {HEAD[:12]}." in sign["text"]
    assert sign["buttons"] == [["Merge OK", "qa-act ok", False], ["Request changes…", "qa-act warn", False],
                               ["Re-run QA", "qa-act", False]]


@needs_node
def test_a_note_on_a_failed_scenario_prefills_request_changes_and_can_be_removed(tmp_path: Path) -> None:
    opened, typed, added, asked, removed, verified = _held(tmp_path, then=(
        _note("Counter is wrong"), _click("Add to request changes"), _click("Request changes…"), _click("Remove"),
        ["click", {"attr": {"data-tone": "ok", "aria-selected": "false"}}]))
    assert opened["selected"] == "qa-2" and opened["noteInput"] and opened["ask"] is None
    assert typed["note"] == "Add to request changes"
    assert added["note"] == "Add to request changesqa-2: Counter is wrongRemove"
    assert asked["ask"] == {"value": "qa-2: Counter is wrong", "send": False}
    assert removed["note"] == "Add to request changes"
    assert verified["selected"] == "qa-1" and not verified["noteInput"] and verified["note"] is None
    assert all(s["posts"] == [] for s in (opened, typed, added, asked, removed, verified))


@needs_node
def test_a_note_added_while_the_box_is_open_is_appended(tmp_path: Path) -> None:
    *_, appended = _held(tmp_path, then=(_click("Request changes…"), ["fill", {"cls": "qa-ask-box", "text": "Look"}],
                                          _note("Counter is wrong"), _click("Add to request changes")))
    assert appended["ask"]["value"] == "Look\nqa-2: Counter is wrong"


@needs_node
def test_typed_text_and_focus_survive_a_status_poll(tmp_path: Path) -> None:
    *_, typed, polled = _held(tmp_path, then=(_click("Request changes…"),
                                              ["fill", {"cls": "qa-ask-box", "text": "Half a thought"}], ["poll", {}]))
    assert typed["ask"]["value"] == polled["ask"]["value"] == "Half a thought"
    assert polled["focused"] == "qa-ask-box"


@needs_node
def test_removing_a_note_takes_its_line_out_of_the_request(tmp_path: Path) -> None:
    *_, asked, removed = _held(tmp_path, then=(_note("Wrong count"), _click("Add to request changes"),
                                               _click("Request changes…"), _click("Remove")))
    assert asked["ask"] == {"value": "qa-2: Wrong count", "send": False}
    assert removed["ask"] == {"value": "", "send": True}


@needs_node
def test_removing_a_note_keeps_the_words_typed_around_it(tmp_path: Path) -> None:
    *_, added, removed = _held(tmp_path, then=(
        _click("Request changes…"), ["fill", {"cls": "qa-ask-box", "text": "Look"}],
        _note("Wrong count"), _click("Add to request changes"), _click("Remove")))
    assert added["ask"]["value"] == "Look\nqa-2: Wrong count"
    assert removed["ask"]["value"] == "Look"


@needs_node
def test_a_note_added_while_the_box_is_closed_is_sent_with_the_typed_words(tmp_path: Path) -> None:
    *_, sent = _held(tmp_path, then=(
        _click("Request changes…"), ["fill", {"cls": "qa-ask-box", "text": "Fix title"}], _click("Request changes…"),
        _note("Wrong count"), _click("Add to request changes"), _click("Request changes…"), _click("Send")))
    assert sent["posts"][0]["body"]["words"] == "Fix title\nqa-2: Wrong count"


def _body(action: str, **extra) -> dict:
    return {"repo": "maxharris1/cleffy", "ticket_id": "40", "action": action, "expect_state": "awaiting-ok",
            "expect_why": "visual-qa-review", "head": HEAD, **extra}


@needs_node
@pytest.mark.parametrize("button,action", [("Merge OK", "ok"), ("Re-run QA", "rerun-qa")])
def test_merge_ok_and_rerun_qa_posts_the_full_head(tmp_path: Path, button: str, action: str) -> None:
    _, done = _held(tmp_path, then=(_click(button),))
    (post,) = done["posts"]
    assert post == {"method": "POST", "csrf": "x", "body": _body(action)}
    assert len(post["body"]["head"]) == 40 and post["body"]["head"] != SHOWN["head_sha_short"]
    assert "Posted. The factory acts on its next poll" in done["sign"]["text"]
    assert POSTED["body"]["url"] in done["sign"]["text"]
    assert [b[2] for b in done["sign"]["buttons"]] == [True] * 3


@needs_node
def test_request_changes_sends_only_with_words(tmp_path: Path) -> None:
    _, opened, blank, sent = _held(tmp_path, then=(
        _click("Request changes…"), ["fill", {"cls": "qa-ask-box", "text": "   "}],
        ["fill", {"cls": "qa-ask-box", "text": "qa-2: Counter is wrong"}]))
    assert opened["ask"] == {"value": "", "send": True}
    assert blank["ask"]["send"] is True and sent["ask"]["send"] is False


@needs_node
def test_request_changes_send_posts_the_words(tmp_path: Path) -> None:
    *_, posted = _held(tmp_path, then=(_click("Request changes…"),
                                    ["fill", {"cls": "qa-ask-box", "text": "Fix the counter"}], _click("Send")))
    assert posted["posts"] == [{"method": "POST", "csrf": "x", "body": _body("request-changes", words="Fix the counter")}]


@needs_node
def test_refused_act_shows_the_reason_and_gives_the_buttons_back(tmp_path: Path) -> None:
    _, refused = _held(tmp_path, then=(_click("Merge OK"),),
                       act={"status": 409, "body": {"error": "not-applicable"}})
    assert "This action no longer applies to the ticket." in refused["sign"]["text"]
    assert [b[2] for b in refused["sign"]["buttons"]] == [False] * 3


@needs_node
def test_refused_act_with_an_unknown_code_names_it(tmp_path: Path) -> None:
    _, refused = _held(tmp_path, then=(_click("Re-run QA"),), act={"status": 400, "body": {"error": "odd"}})
    assert "The server refused the action (odd)." in refused["sign"]["text"]


@needs_node
def test_refused_head_changed_disables_the_buttons_until_the_new_commit_is_taken(tmp_path: Path) -> None:
    _, moved, polled = _held(tmp_path, then=(_click("Merge OK"), ["poll", {}]),
                             act={"status": 409, "body": {"error": "head-changed", "head": "7b" * 20}})
    for strip in (moved, polled):
        assert MOVED_ON in strip["sign"]["text"]
        assert strip["sign"]["buttons"][0] == ["Answer for 7b7b7b7", "in-head-take", False]
        assert [b[2] for b in strip["sign"]["buttons"][1:]] == [True] * 3


@needs_node
@pytest.mark.parametrize("actions,shown", [
    ([], []), (["ok"], ["Merge OK"]), (["request-changes", "rerun-qa"], BUTTONS[1:]),
    (["ok", "approve-plan", "answer", "another-round"], ["Merge OK"]),
    (["waive-qa"], ["Waive QA"]), (["ok", "request-changes", "rerun-qa", "waive-qa"], [*BUTTONS, "Waive QA"]),
])
def test_gate_each_button_needs_its_action_on_the_row(tmp_path: Path, actions: list, shown: list) -> None:
    (strip,) = _held(tmp_path, ticket={**HELD, "actions": actions})
    assert "2 of 4 verified" in strip["view"]
    assert [b[0] for b in (strip["sign"] or {"buttons": []})["buttons"]] == shown
    assert ("Waiting on you." in strip["view"]) == bool(shown)
    assert strip["noteInput"] == ("request-changes" in actions)


@needs_node
def test_gate_a_detail_with_no_full_head_has_no_sign_off(tmp_path: Path) -> None:
    (strip,) = _held(tmp_path, detail=GRADED)
    assert "2 of 4 verified" in strip["view"] and strip["sign"] is None and not strip["noteInput"]


@needs_node
@pytest.mark.parametrize("session", SUMMARY_SESSIONS.values(), ids=SUMMARY_SESSIONS.keys())
def test_gate_without_qa_detail_there_is_no_sign_off(tmp_path: Path, session: dict) -> None:
    (strip,) = _held(tmp_path, session=session)
    assert "Summary only." in strip["view"] and "Waiting on you." not in strip["view"]


@needs_node
def test_gate_a_non_approver_has_no_sign_off(tmp_path: Path) -> None:
    (strip,) = _qa_cell(tmp_path, {"/api/session": QA_SESSION,
                                   f"/api/qa/runs/{RUN_ID}": {"status": 403, "body": {"error": "not-approver"}}},
                        harness=SIGN_HARNESS, ticket=HELD)
    assert "Could not load this run's detail." in strip["view"] and strip["sign"] is None


@needs_node
@pytest.mark.parametrize("status,error,said", [
    (401, "no-session", "Your GitHub sign-in has ended."),
    (403, "csrf", "Your GitHub sign-in has ended."),
    (403, "not-approver", "Only the factory's approver can act from the dashboard. Nothing was posted."),
])
def test_gate_a_refused_session_takes_the_sign_off_away_and_says_why(tmp_path: Path, status: int, error: str,
                                                                     said: str) -> None:
    _, refused, polled = _held(tmp_path, then=(_click("Merge OK"), ["poll", {}]),
                               act={"status": status, "body": {"error": error}})
    for strip in (refused, polled):
        assert strip["sign"] is None and not strip["noteInput"], strip["view"]
        assert said in strip["view"] and "2 of 4 verified" not in strip["view"]
    assert len(polled["posts"]) == 1


@needs_node
def test_an_act_that_returns_after_sign_out_does_not_hold_the_buttons_on_sign_in(tmp_path: Path) -> None:
    deferred = {"status": 409, "body": {"error": "not-applicable"}, "defer": True}
    _, sending, *_, back = _held(tmp_path, api=SIGN_IN, act=deferred, then=(
        _click("Merge OK"), SIGN_OUT_AND_IN[0], ["release", {}], *SIGN_OUT_AND_IN[1:], ["poll", {}]))
    assert [b[2] for b in sending["sign"]["buttons"]] == [True] * 3
    assert [b[2] for b in back["sign"]["buttons"]] == [False] * 3
    assert "Your GitHub sign-in has ended." not in back["view"]


PARKED = {"state": "waiting-max", "wait": {"why": "qa-parked"}, "actions": ["answer", "waive-qa", "close", "hand-off"]}
BLOCKED_RUN = {**SHOWN, "verdict": "BLOCKED", "reason": "No lane could boot the dashboard.", "scenarios": []}


@needs_node
def test_blocked_qa_cannot_offer_merge_ok_from_the_run_or_ticket_band(tmp_path: Path) -> None:
    detail = {**SHOWN, "verdict": "BLOCKED", "reason": "Base lane timed out."}
    _, opened = _held(tmp_path, detail=detail, then=(["click", {"cls": "tb-wait"}],))
    assert [button[0] for button in opened["sign"]["buttons"]] == ["Request changes…", "Re-run QA"]
    assert "ok" not in dict(opened["band"]["buttons"])


def _cancelled(reason: str) -> dict:
    return {**SHOWN, "state": "cancelled", "verdict": None, "reason": reason}


@needs_node
def test_waive_qa_posts_the_full_head(tmp_path: Path) -> None:
    _, done = _held(tmp_path, then=(_click("Waive QA"),), ticket=PARKED, detail=BLOCKED_RUN)
    (post,) = done["posts"]
    assert post == {"method": "POST", "csrf": "x", "body": {**_body("waive-qa"), "expect_state": "waiting-max",
                                                            "expect_why": "qa-parked"}}
    assert len(post["body"]["head"]) == 40 and post["body"]["head"] != SHOWN["head_sha_short"]
    assert "Posted. The factory acts on its next poll" in done["sign"]["text"]
    assert POSTED["body"]["url"] in done["sign"]["text"]
    assert done["sign"]["buttons"] == [["Waive QA", "qa-act warn", True]]


@needs_node
def test_waive_qa_head_changed_disables_it_for_good(tmp_path: Path) -> None:
    _, moved, polled = _held(tmp_path, then=(_click("Waive QA"), ["poll", {}]), ticket=PARKED,
                             detail=_cancelled("job-failed"),
                             act={"status": 409, "body": {"error": "head-changed", "head": "7b" * 20}})
    for strip in (moved, polled):
        assert (f"Waive QA is off: a waiver counts only for commit {HEAD[:7]}, which QA was parked on, "
                "and the PR is now at 7b7b7b7.") in strip["sign"]["text"]
        assert strip["sign"]["buttons"] == [["Waive QA", "qa-act warn", True]]
    assert len(polled["posts"]) == 1


@needs_node
@pytest.mark.parametrize("detail,said", [
    (BLOCKED_RUN, "No lane could boot the dashboard."),
    (_cancelled("job-failed"), "The QA job failed before it reported."),
    (_cancelled("job-cancelled"), "The QA job was cancelled before it reported."),
    (_cancelled("lane-lost"), "This QA run was cancelled."),
], ids=["blocked", "job-failed", "job-cancelled", "other-reason"])
def test_a_parked_terminal_run_offers_waive_qa(tmp_path: Path, detail: dict, said: str) -> None:
    (strip,) = _held(tmp_path, ticket=PARKED, detail=detail, polls=2)[-1:]
    sign = strip["sign"]
    assert sign["buttons"] == [["Waive QA", "qa-act warn", False]]
    assert sign["after"] == "qa-says"
    assert "Waiting on you." in sign["text"] and f"Your answer is tied to head {HEAD[:12]}." in sign["text"]
    assert said in strip["view"] and "No verdicts yet." not in strip["view"] and "verified" not in strip["view"]
    assert strip["rereads"] == 0
    cancelled = detail["state"] == "cancelled"
    assert ("CANCELLED" in strip["view"]) == cancelled
    assert ("Did QA call this run correctly?" in strip["view"]) != cancelled


def _published_history(tmp_path: Path, outcome: str) -> list[dict]:
    def build(connection) -> None:
        if outcome == "BLOCKED":
            _run(connection, "a" * 32, "501", head="h1", state="cancelled", reason="job-failed")
            _run(connection, RUN_ID, "501", head="h1", result="BLOCKED", finished_at=NOW - 1000)
        else:
            _run(connection, "a" * 32, "501", head="h1", result="BLOCKED", finished_at=NOW - 2000)
            _run(connection, RUN_ID, "501", head="h1", state="cancelled", reason=outcome)

    (tmp_path / "db").mkdir()
    db, log = _qa_db(tmp_path / "db", build)
    return json.loads(tickets_json(collect_snapshot(db, log, now=NOW)))["tickets"][QA_TICKET]["qa"]


@needs_node
@pytest.mark.parametrize("outcome,detail", [
    ("job-failed", _cancelled("job-failed")), ("job-cancelled", _cancelled("job-cancelled")), ("BLOCKED", BLOCKED_RUN),
])
@pytest.mark.parametrize("route", ["job", "qa"])
def test_the_published_history_opens_a_parked_run_with_waive_qa(
        tmp_path: Path, outcome: str, detail: dict, route: str) -> None:
    history = _published_history(tmp_path, outcome)
    assert RUN_ID in ["".join(run["run"]) for run in history]
    (strip,) = _held(tmp_path, ticket=PARKED, detail=detail, qa=history,
                     tail=f"&qa={RUN_ID}" if route == "qa" else None, same_hash=route == "job")
    assert f"/api/qa/runs/{RUN_ID}" in strip["asks"]
    assert strip["sign"]["buttons"] == [["Waive QA", "qa-act warn", False]]


@needs_node
@pytest.mark.parametrize("action,ticket,detail", [
    ("ok", HELD, SHOWN), ("rerun-qa", HELD, SHOWN), ("waive-qa", PARKED, BLOCKED_RUN),
], ids=["ok", "rerun-qa", "waive-qa"])
def test_band_qa_action_stays_tied_to_shown_head_and_ignores_moved_api_head(
        tmp_path: Path, action: str, ticket: dict, detail: dict) -> None:
    *_, done = _held(tmp_path, ticket=ticket, detail=detail, api={"/api/head": {"status": 200, "body": {"head": NEW_HEAD}}},
                     then=(["click", {"cls": "tb-wait"}], ["click", {"attr": {"data-band-act": action}}]))
    assert "/api/head" not in done["asks"]
    assert [p["body"]["head"] for p in done["posts"]] == [HEAD]
    assert done["posts"][0]["body"]["action"] == action


@needs_node
def test_band_request_changes_stays_tied_to_shown_head(tmp_path: Path) -> None:
    *_, done = _held(tmp_path, api={"/api/head": {"status": 200, "body": {"head": NEW_HEAD}}}, then=(
        ["click", {"cls": "tb-wait"}], ["click", {"attr": {"data-band-act": "request-changes"}}],
        ["fill", {"cls": "tb-ask-box", "text": "Fix the counter"}], ["click", {"button": "Send", "cls": "tb-act"}]))
    assert "/api/head" not in done["asks"]
    assert [p["body"]["head"] for p in done["posts"]] == [HEAD]
    assert done["posts"][0]["body"]["words"] == "Fix the counter"


MOVED_ON = f"The PR moved on: this ask was about commit {HEAD[:7]}, and the PR is now at 7b7b7b7."
TAKE = ["click", {"button": "Answer for 7b7b7b7", "cls": "in-head-take"}]


@needs_node
@pytest.mark.parametrize("first", ["band", "page"])
def test_a_push_during_a_visual_qa_wait_asks_for_the_new_commit_in_both_places(tmp_path: Path, first: str) -> None:
    band = ["click", {"attr": {"data-band-act": "ok"}}]
    *_, moved, polled, _, posted = _held(
        tmp_path, act=[{"status": 409, "body": {"error": "head-changed", "head": NEW_HEAD}}, POSTED],
        then=(["click", {"cls": "tb-wait"}], band if first == "band" else _click("Merge OK"), ["poll", {}], TAKE,
              _click("Merge OK") if first == "band" else band))
    for strip in (moved, polled):
        for place in ("band", "sign"):
            assert MOVED_ON in strip[place]["text"] and "Reload" not in strip[place]["text"]
        assert dict(strip["band"]["buttons"])["ok"] is True
        assert ["Merge OK", "qa-act ok", True] in strip["sign"]["buttons"]
    assert [p["body"]["head"] for p in posted["posts"]] == [HEAD, NEW_HEAD]


def _asked(head: str) -> dict:
    return {**HELD, "asked_head_parts": [head[:16], head[16:32], head[32:]]}


@needs_node
@pytest.mark.parametrize("place", ["band", "page"])
def test_an_ask_for_another_commit_than_the_qa_run_takes_the_extra_step(tmp_path: Path, place: str) -> None:
    press = ["click", {"attr": {"data-band-act": "ok"}}] if place == "band" else _click("Merge OK")
    *_, opened, early, taken, posted = _held(
        tmp_path, ticket=_asked(NEW_HEAD),
        then=(["click", {"cls": "tb-wait"}], press, ["click", {"button": f"Answer for {HEAD[:7]}", "cls": "in-head-take"}],
              press))
    said = f"This ask was about commit 7b7b7b7, and the QA run checked {HEAD[:7]}."
    for strip in (opened, early):
        assert said in strip["band"]["text"] and said in strip["sign"]["text"]
        assert all(b[2] for b in strip["sign"]["buttons"] if b[1].startswith("qa-act"))
    assert early["posts"] == []
    assert f"Your answer is tied to head {HEAD[:12]}." in taken["sign"]["text"]
    assert [p["body"]["head"] for p in posted["posts"]] == [HEAD]


@needs_node
def test_words_typed_on_the_qa_run_page_outlive_a_push(tmp_path: Path) -> None:
    send = ["click", {"button": "Send", "cls": "qa-act"}]
    *_, moved, taken, posted = _held(
        tmp_path, ticket=_asked(HEAD), act=[{"status": 409, "body": {"error": "head-changed", "head": NEW_HEAD}}, POSTED],
        then=(_click("Request changes…"), ["fill", {"cls": "qa-ask-box", "text": "Fix the counter"}], send, TAKE, send))
    assert moved["ask"] == {"value": "Fix the counter", "send": True}
    assert taken["ask"] == {"value": "Fix the counter", "send": False}
    assert [(p["body"]["head"], p["body"]["words"]) for p in posted["posts"]] == [
        (HEAD, "Fix the counter"), (NEW_HEAD, "Fix the counter")]


@needs_node
def test_band_qa_without_full_head_disables_head_bound_actions(tmp_path: Path) -> None:
    *_, clicked = _held(tmp_path, detail=GRADED, api={"/api/head": {"status": 200, "body": {"head": NEW_HEAD}}},
                        then=(["click", {"cls": "tb-wait"}], ["click", {"attr": {"data-band-act": "ok"}}]))
    assert "/api/head" not in clicked["asks"] and clicked["posts"] == []
    assert dict(clicked["band"]["buttons"])["ok"] is True


@needs_node
@pytest.mark.parametrize("first", ["band", "qa"])
def test_band_and_qa_signoff_share_pending_and_posted_state_for_same_wait(tmp_path: Path, first: str) -> None:
    band_click = ["click", {"attr": {"data-band-act": "ok"}}]
    qa_click = ["click", {"button": "Merge OK", "cls": "qa-act"}]
    order = (["click", {"cls": "tb-wait"}], band_click, qa_click) if first == "band" else (
        qa_click, ["click", {"cls": "tb-wait"}], band_click)
    *_, after_second = _held(tmp_path, act=POSTED, api={"/api/head": {"status": 200, "body": {"head": HEAD}}}, then=order)
    assert len(after_second["posts"]) == 1
    assert all(b[2] for b in after_second["sign"]["buttons"])
    assert all(disabled for _, disabled in after_second["band"]["buttons"])


@needs_node
@pytest.mark.parametrize("first", ["band", "qa"])
def test_band_and_qa_signoff_block_duplicate_while_sending_in_flight(tmp_path: Path, first: str) -> None:
    band_click = ["click", {"attr": {"data-band-act": "ok"}}]
    qa_click = ["click", {"button": "Merge OK", "cls": "qa-act"}]
    order = (["click", {"cls": "tb-wait"}], band_click, qa_click, ["release", {}]) if first == "band" else (
        qa_click, ["click", {"cls": "tb-wait"}], band_click, ["release", {}])
    *_, after_second, released = _held(tmp_path, act={**POSTED, "defer": True},
                                       api={"/api/head": {"status": 200, "body": {"head": HEAD}}}, then=order)
    assert len(after_second["posts"]) == 1 and len(released["posts"]) == 1
    assert all(b[2] for b in after_second["sign"]["buttons"])
    assert all(disabled for _, disabled in after_second["band"]["buttons"])


SECOND_JOB, QA_JOB = f"{1:016x}" + "f" * 16, f"{0:016x}" + "f" * 16
NEW_RUN_ID = "1" * 32
NEW_QA = {**QA_RUN, "run": [NEW_RUN_ID[:16], NEW_RUN_ID[16:]]}
NEW_SHOWN = {**GRADED, "run_id": NEW_RUN_ID, "head_parts": [NEW_HEAD[:20], NEW_HEAD[20:]], "head_sha_short": NEW_HEAD[:12]}


@needs_node
def test_band_displays_and_posts_current_head_across_qa_and_job_switches(tmp_path: Path) -> None:
    _, opened, on_older, returned, clicked = _held(
        tmp_path, same_hash=False, tail=f"&job={SECOND_JOB}", qa=[NEW_QA, QA_RUN],
        api={f"/api/qa/runs/{NEW_RUN_ID}": {"status": 200, "body": NEW_SHOWN}},
        then=(["click", {"cls": "tb-wait"}], ["hashchange", f"{HASH}&job={QA_JOB}"],
              ["hashchange", f"{HASH}&job={SECOND_JOB}"], ["click", {"attr": {"data-band-act": "ok"}}]))
    assert f"Your answer is tied to head {NEW_HEAD[:12]}." in opened["band"]["text"]
    assert f"Your answer is tied to head {HEAD[:12]}." in on_older["band"]["text"]
    assert f"Your answer is tied to head {NEW_HEAD[:12]}." in returned["band"]["text"]
    assert HEAD[:12] not in returned["band"]["text"]
    assert [p["body"]["head"] for p in clicked["posts"]] == [NEW_HEAD]


@needs_node
def test_band_request_changes_closes_when_displayed_head_changes(tmp_path: Path) -> None:
    *_, asked, switched = _held(
        tmp_path, same_hash=False, qa=[NEW_QA, QA_RUN],
        api={f"/api/qa/runs/{NEW_RUN_ID}": {"status": 200, "body": NEW_SHOWN}},
        then=(["click", {"cls": "tb-wait"}], ["click", {"attr": {"data-band-act": "request-changes"}}],
              ["hashchange", f"{HASH}&job={SECOND_JOB}"]))
    assert "Send" in [label for label, _ in asked["band"]["buttons"]]
    assert "Send" not in [label for label, _ in switched["band"]["buttons"]]
    assert f"Your answer is tied to head {NEW_HEAD[:12]}." in switched["band"]["text"]


@needs_node
@pytest.mark.parametrize("reply,said", [
    (POSTED, "Posted. The factory acts on its next poll"),
    ({"status": 409, "body": {"error": "head-changed", "head": NEW_HEAD}}, MOVED_ON),
], ids=["posted", "head-changed"])
def test_qa_act_outcome_survives_view_switch_and_blocks_duplicate_band_click(
        tmp_path: Path, reply: dict, said: str) -> None:
    *_, after_band = _held(
        tmp_path, same_hash=False, act=[{**reply, "defer": True}, POSTED],
        then=(["click", {"cls": "tb-wait"}], _click("Merge OK"), ["hashchange", f"{HASH}&job={SECOND_JOB}"],
              ["release", {}], ["hashchange", f"{HASH}&job={QA_JOB}"], ["click", {"attr": {"data-band-act": "ok"}}]))
    assert len(after_band["posts"]) == 1
    assert said in after_band["band"]["text"] and said in after_band["sign"]["text"]
    assert dict(after_band["band"]["buttons"])["ok"] is True
    assert ["Merge OK", "qa-act ok", True] in after_band["sign"]["buttons"]
