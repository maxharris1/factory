"""The commit an answer is sent for is the commit the page showed."""

from __future__ import annotations

import copy
import hashlib
from pathlib import Path

import pytest

from lib.dashboard import collect_snapshot
from tests.dashboard_test_support import needs_node
from tests.test_dashboard import NOW
from tests.test_dashboard_inbox import (  # noqa: F401
    ACT_URL, HEAD, HEAD_OK, HEAD_URL, PICK, SESSION, _bumped, _card, _sole, _waiting, seeded,
)
from tests.test_dashboard_inbox_keys import _run
from tests.test_dashboard_inbox_packets import WAITING, _awaiting_ok, _qa_parked, _visual_qa_review, substance_db
from tests.test_dashboard_run_end import ASK_URL, END, SIGNED_IN, _ask_snapshot, _ended
from tests.test_dashboard_story import _query
from tests.test_dashboard_ticket_band_actions import HELD_ADDRESS, _held_snapshot, _run_band

SEEN, PUSHED = "c" * 40, "d" * 40
FULL = hashlib.sha1(b"a real-looking commit").hexdigest()
OK = ["press", ["data-act", "ok"]]
SETTLE = ["settle", None]
MOVED_ON = "The PR moved on: this ask was about commit ccccccc, and the PR is now at aaaaaaa."
TAKE = ["button", "Answer for aaaaaaa"]
ACT_OK = {ACT_URL: {"status": 201, "body": {}}}


def _asked(row: dict, head: str | None) -> dict:
    return {**row, **({"asked_head_parts": [head[:16], head[16:32], head[32:]]} if head else {})}


def _held(seeded: dict, asked: str | None, actions: tuple[str, ...] = ("ok", "close")) -> dict:  # noqa: F811
    return _sole(seeded, _asked(_waiting(seeded["tickets"][0], "awaiting-ok", comment_id=None, actions=actions), asked))


def _sent(out: dict) -> list[str]:
    return [post["body"].get("head") for post in out["posts"] if post["url"] == ACT_URL]


def _snaps(out: dict) -> list[str]:
    return [step["snap"]["in-card"] for step in out["steps"] if "snap" in step]


CARD = ["snap", ["in-card"]]


@pytest.mark.parametrize("seed", [_awaiting_ok, _visual_qa_review, _qa_parked])
def test_the_ticket_row_carries_the_commit_its_ask_was_recorded_for(tmp_path: Path, seed) -> None:
    def full(connection) -> None:
        seed(connection)
        connection.execute("UPDATE ship_holds SET head = ?", (FULL,))
        connection.execute("UPDATE ticket_state SET paused_head = ? WHERE paused_head IS NOT NULL", (FULL,))
        connection.execute("UPDATE qa_runs SET head = ?", (FULL,))

    db, log = substance_db(tmp_path, full)[:2]
    (row,) = [t for t in collect_snapshot(db, log, now=NOW)["tickets"] if t["ticket_id"] == WAITING]
    assert row["asked_head_parts"] == [FULL[:16], FULL[16:32], FULL[32:]]


def test_a_hold_without_a_full_commit_or_a_ticket_that_waits_on_neither_has_no_asked_commit(tmp_path: Path) -> None:
    db, log = substance_db(tmp_path, _awaiting_ok)[:2]  # its hold names "h2"
    assert all("asked_head_parts" not in row for row in collect_snapshot(db, log, now=NOW)["tickets"])


@needs_node
@pytest.mark.parametrize("asked", [HEAD, None])
def test_the_inbox_card_names_the_commit_and_one_press_sends_it(tmp_path: Path, seeded: dict,  # noqa: F811
                                                                asked: str | None) -> None:
    out = _card(tmp_path, _held(seeded, asked), SESSION | HEAD_OK | ACT_OK, [
        CARD, OK, SETTLE, ["button", "Send now"], SETTLE])
    assert "Your answer is for commit aaaaaaa." in _snaps(out)[0] and "Answer for" not in _snaps(out)[0]
    assert _sent(out) == [HEAD]


@needs_node
def test_an_older_ask_is_not_answered_until_the_reader_takes_the_new_commit(tmp_path: Path, seeded: dict) -> None:  # noqa: F811
    out = _card(tmp_path, _held(seeded, SEEN), SESSION | HEAD_OK | ACT_OK, [
        CARD, ["tiles", None], ["force", ["data-act", "ok"]], ["timers", None], ["posted", None],
        TAKE, SETTLE, CARD, OK, SETTLE, ["button", "Send now"], SETTLE])
    before, after = _snaps(out)
    assert MOVED_ON in before and "Your answer is for commit" not in before
    assert f'href="https://github.com/acme/app/compare/{SEEN}...{HEAD}"' in before
    (tiles,) = [step["tiles"] for step in out["steps"] if "tiles" in step]
    assert tiles == [{"act": "ok", "disabled": True}, {"act": "close", "disabled": False}]
    assert {"force": ["data-act", "ok"], "disabled": True} in out["steps"] and {"posted": 1} in out["steps"]
    assert "Your answer is for commit aaaaaaa." in after and "moved on" not in after
    assert _sent(out) == [HEAD]


@needs_node
def test_a_digit_key_does_not_answer_an_older_ask(tmp_path: Path, seeded: dict) -> None:  # noqa: F811
    api = SESSION | HEAD_OK | ACT_OK
    out = _run(tmp_path, _held(seeded, SEEN), api, [
        PICK, SETTLE, ["key", "1"], SETTLE, ["timers", None], ["acted", None], TAKE, ["key", "1"], SETTLE,
        ["button", "Send now"], SETTLE])
    assert {"acted": 0} in out["steps"]
    assert _sent(out) == [HEAD]


@needs_node
def test_a_push_during_the_undo_wait_posts_nothing_and_asks_again(tmp_path: Path, seeded: dict) -> None:  # noqa: F811
    api = SESSION | {HEAD_URL: {"status": 200, "body": {"head": SEEN}},
                     ACT_URL: [{"status": 409, "body": {"error": "head-changed", "head": HEAD}},
                               {"status": 201, "body": {}}]}
    snapshot = _held(seeded, SEEN)
    out = _card(tmp_path, snapshot, api, [
        OK, SETTLE, ["button", "Send now"], SETTLE, CARD, ["poll", _bumped(snapshot)], SETTLE,
        ["force", ["data-act", "ok"]], ["timers", None], TAKE, OK, SETTLE, ["button", "Send now"], SETTLE])
    assert MOVED_ON in _snaps(out)[0]
    assert {"force": ["data-act", "ok"], "disabled": True} in out["steps"]
    assert _sent(out) == [SEEN, HEAD]


@needs_node
def test_a_hold_renewed_under_an_open_card_does_not_swap_the_commit_silently(tmp_path: Path, seeded: dict) -> None:  # noqa: F811
    api = SESSION | ACT_OK | {HEAD_URL: [{"status": 200, "body": {"head": SEEN}}, HEAD_OK[HEAD_URL]]}
    snapshot = _held(seeded, SEEN)
    renewed = _bumped(snapshot)
    renewed["tickets"][0] = _asked(renewed["tickets"][0], HEAD)
    out = _card(tmp_path, snapshot, api, [
        CARD, ["poll", renewed], SETTLE, CARD, ["force", ["data-act", "ok"]], ["timers", None], TAKE, CARD, OK, SETTLE,
        ["button", "Send now"], SETTLE])
    first, swapped, taken = _snaps(out)
    assert "Your answer is for commit ccccccc." in first and MOVED_ON in swapped
    assert "Your answer is for commit aaaaaaa." in taken
    assert _sent(out) == [HEAD]


@needs_node
def test_a_poll_that_renews_the_hold_does_not_drop_a_held_answer(tmp_path: Path, seeded: dict) -> None:  # noqa: F811
    snapshot = _held(seeded, SEEN)
    renewed = _bumped(snapshot)
    renewed["tickets"][0] = _asked(renewed["tickets"][0], HEAD)
    out = _card(tmp_path, snapshot, SESSION | HEAD_OK | ACT_OK, [
        TAKE, OK, SETTLE, ["poll", renewed], SETTLE, ["button", "Send now"], SETTLE])
    assert _sent(out) == [HEAD]


WAIVE = ["press", ["data-act", "waive-qa"]]
WAIVE_OFF = "Waive QA is off: a waiver counts only for commit ccccccc, which QA was parked on, and the PR is now at"


def _parked(seeded: dict, asked: str) -> dict:  # noqa: F811
    actions = ("answer", "waive-qa", "close")
    return _sole(seeded, _asked(_waiting(seeded["tickets"][0], "qa-parked", comment_id=None, actions=actions), asked))


@needs_node
def test_qa_is_not_waived_for_a_commit_after_the_parked_one(tmp_path: Path, seeded: dict) -> None:  # noqa: F811
    out = _card(tmp_path, _parked(seeded, SEEN), SESSION | HEAD_OK | ACT_OK, [
        CARD, ["tiles", None], ["force", WAIVE[1]], ["timers", None], ["posted", None]])
    (card,) = _snaps(out)
    assert f"{WAIVE_OFF} aaaaaaa." in card and "Answer for" not in card
    (tiles,) = [step["tiles"] for step in out["steps"] if "tiles" in step]
    assert tiles == [{"act": "answer", "disabled": False}, {"act": "waive-qa", "disabled": True},
                     {"act": "close", "disabled": False}]
    assert _sent(out) == []


@needs_node
def test_qa_is_waived_for_the_parked_commit_and_no_longer_after_a_push(tmp_path: Path, seeded: dict) -> None:  # noqa: F811
    api = SESSION | {HEAD_URL: {"status": 200, "body": {"head": SEEN}},
                     ACT_URL: {"status": 409, "body": {"error": "head-changed", "head": PUSHED}}}
    out = _card(tmp_path, _parked(seeded, SEEN), api, [
        CARD, WAIVE, SETTLE, ["button", "Send now"], SETTLE, CARD, ["force", WAIVE[1]], ["timers", None]])
    before, after = _snaps(out)
    assert "Your answer is for commit ccccccc." in before and f"{WAIVE_OFF} ddddddd." in after
    toast = out["html"]["in-toast"]
    assert "A waiver counts only for the commit QA was parked on. Nothing was posted." in toast
    assert "send again" not in toast
    assert _sent(out) == [SEEN]


PRESS = ["click", {"button": "Merge OK", "cls": "re-open"}]


def _hold_snapshot(tmp_path: Path, asked: str | None = None, actions: tuple[str, ...] = ("ok",)) -> dict:
    snapshot = _ask_snapshot(tmp_path)
    snapshot["tickets"][0].update(state="awaiting-ok", wait={"why": "awaiting-ok", "comment_id": "123"},
                                  actions=list(actions))
    snapshot["tickets"][0] = _asked(snapshot["tickets"][0], asked)
    return snapshot


def _run_heads(out: dict) -> list[str]:
    return [step["post"]["head"] for step in out["steps"] if "post" in step and "action" in step["post"]]


def _foots(out: dict) -> list[dict]:
    return [step["ended"] for step in out["steps"] if "ended" in step]


@needs_node
@pytest.mark.parametrize("asked", [SEEN, None])
def test_the_run_page_names_the_commit_before_the_button_can_be_pressed(tmp_path: Path, asked: str | None) -> None:
    api = {**SIGNED_IN, "/api/head": {"status": 200, "body": {"head": SEEN}}, "/api/act": {"status": 201, "body": {}}}
    out = _ended(tmp_path, _hold_snapshot(tmp_path, asked), ASK_URL, [SETTLE, END, PRESS, SETTLE], api)
    assert "Your answer is for commit ccccccc." in _foots(out)[0]["foot"]
    assert _run_heads(out) == [SEEN]


@needs_node
def test_the_run_page_stops_when_the_commit_it_named_has_moved(tmp_path: Path) -> None:
    api = {**SIGNED_IN, "/api/head": {"status": 200, "body": {"head": SEEN}},
           "/api/act": {"status": 409, "body": {"error": "head-changed", "head": PUSHED}}}
    out = _ended(tmp_path, _hold_snapshot(tmp_path), ASK_URL, [SETTLE, PRESS, SETTLE, END, PRESS, SETTLE], api)
    foot = _foots(out)[0]["foot"]
    assert "The PR head moved to ddddddd." in foot and "Your answer is for commit ddddddd." in foot
    assert out["asks"].count("/api/head") == 1
    assert _run_heads(out) == [SEEN, PUSHED]


@needs_node
def test_a_push_after_the_run_page_named_the_asked_commit_takes_the_same_step(tmp_path: Path) -> None:
    api = {**SIGNED_IN, "/api/head": {"status": 200, "body": {"head": SEEN}},
           "/api/act": {"status": 409, "body": {"error": "head-changed", "head": PUSHED}}}
    out = _ended(tmp_path, _hold_snapshot(tmp_path, SEEN), ASK_URL, [
        SETTLE, PRESS, SETTLE, END, PRESS, SETTLE,
        ["click", {"button": "Answer for ddddddd", "cls": "in-head-take"}], PRESS, SETTLE], api)
    foot = _foots(out)[0]["foot"]
    assert "The PR moved on: this ask was about commit ccccccc, and the PR is now at ddddddd." in foot
    assert "send again" not in foot
    assert _run_heads(out) == [SEEN, PUSHED]


@needs_node
def test_the_run_page_does_not_answer_an_older_ask_until_the_new_commit_is_taken(tmp_path: Path) -> None:
    api = {**SIGNED_IN, "/api/head": {"status": 200, "body": {"head": PUSHED}}, "/api/act": {"status": 201, "body": {}}}
    out = _ended(tmp_path, _hold_snapshot(tmp_path, SEEN), ASK_URL, [
        SETTLE, END, PRESS, SETTLE, ["click", {"button": "Answer for ddddddd", "cls": "in-head-take"}], END, PRESS, SETTLE], api)
    before, after = [ended["foot"] for ended in _foots(out)]
    assert "The PR moved on: this ask was about commit ccccccc, and the PR is now at ddddddd." in before
    assert "Your answer is for commit ddddddd." in after
    acts = [n for n, step in enumerate(out["steps"]) if "action" in step.get("post", {})]
    taken = [n for n, step in enumerate(out["steps"]) if step.get("click", {}).get("cls") == "in-head-take"]
    assert _run_heads(out) == [PUSHED] and acts > taken


@needs_node
def test_taking_the_new_commit_on_the_run_page_frees_the_open_next_panel_too(tmp_path: Path) -> None:
    api = {**SIGNED_IN, "/api/head": {"status": 200, "body": {"head": PUSHED}}, "/api/act": {"status": 201, "body": {}}}
    out = _ended(tmp_path, _hold_snapshot(tmp_path, SEEN), ASK_URL, [
        SETTLE, ["click", {"cls": "tb-wait"}], SETTLE,
        ["click", {"button": "Answer for ddddddd", "within": {"id": "run-composer"}}]], api)
    page = out["html"]["storyview"]
    assert "Your answer is tied to head dddddddddddd." in page and "The PR moved on" not in page


@needs_node
def test_the_run_page_sends_nothing_without_a_commit(tmp_path: Path) -> None:
    api = {**SIGNED_IN, "/api/head": {"status": 502, "body": {"error": "github"}}}
    out = _ended(tmp_path, _hold_snapshot(tmp_path), ASK_URL, [SETTLE, PRESS, SETTLE, END], api)
    assert "The dashboard could not read the PR head." in _foots(out)[-1]["foot"]
    assert "/api/act" not in out["asks"]


def _qa_wait_snapshot(tmp_path: Path) -> tuple[dict, dict]:
    snapshot, run = _hold_snapshot(tmp_path, SEEN, ("ok", "request-changes")), "e" * 32
    snapshot["tickets"][0].update(wait={"why": "visual-qa-review", "comment_id": "123"},
                                  visual_qa={"run": [run[:16], run[16:]], "result": "PASS"})
    session = {"signed_in": True, "login": "max", "csrf": "x", "qa_detail": True}
    api = {**SIGNED_IN, "/api/session": {"status": 200, "body": session},
           f"/api/qa/runs/{run}": {"status": 200, "body": {"run_id": run, "state": "reported",
                                                           "head_parts": [SEEN[:20], SEEN[20:]]}},
           "/api/act": [{"status": 409, "body": {"error": "head-changed", "head": PUSHED}}, {"status": 201, "body": {}}]}
    return snapshot, api


TAKE_PUSHED = ["click", {"button": "Answer for ddddddd", "cls": "in-head-take"}]


@needs_node
def test_a_push_during_a_visual_qa_wait_takes_the_same_step_on_the_run_page(tmp_path: Path) -> None:
    snapshot, api = _qa_wait_snapshot(tmp_path)
    out = _ended(tmp_path, snapshot, ASK_URL, [SETTLE, END, PRESS, SETTLE, END, TAKE_PUSHED, END, PRESS, SETTLE], api)
    named, moved, taken = _foots(out)
    assert "Your answer is for commit ccccccc." in named["foot"]
    assert "The PR moved on: this ask was about commit ccccccc, and the PR is now at ddddddd." in moved["foot"]
    assert "Reload" not in moved["foot"] and moved["off"] == ["Merge OK", "Request changes"]
    assert "Your answer is for commit ddddddd." in taken["foot"] and taken["off"] == []
    assert _run_heads(out) == [SEEN, PUSHED]


@needs_node
def test_the_run_page_does_not_waive_qa_for_a_commit_after_the_parked_one(tmp_path: Path) -> None:
    snapshot = _hold_snapshot(tmp_path, SEEN, ("answer", "waive-qa", "close"))
    snapshot["tickets"][0].update(state="waiting-max", wait={"why": "qa-parked", "comment_id": "123"})
    api = {**SIGNED_IN, "/api/head": {"status": 200, "body": {"head": PUSHED}}}
    out = _ended(tmp_path, snapshot, ASK_URL, [
        SETTLE, END, ["click", {"button": "Waive QA", "cls": "re-open"}], SETTLE], api)
    (foot,) = _foots(out)
    assert f"{WAIVE_OFF} ddddddd." in foot["foot"]
    assert foot["off"] == ["Waive QA"] and "Answer for ddddddd" not in foot["buttons"]
    assert _run_heads(out) == []


@needs_node
def test_a_push_while_words_are_typed_on_the_run_page_keeps_them(tmp_path: Path) -> None:
    snapshot, api = _qa_wait_snapshot(tmp_path)
    send = ["click", {"button": "Send", "cls": "rv-send"}]
    write = [["click", {"button": "Request changes", "cls": "re-open"}], ["type", "Fix the footer."], send, SETTLE, END]
    out = _ended(tmp_path, snapshot, ASK_URL, [SETTLE, *write, TAKE_PUSHED, send, SETTLE], copy.deepcopy(api))
    (moved,) = _foots(out)
    assert moved["draft"] == "Fix the footer." and moved["off"] == ["Send"]
    assert "The PR moved on" in moved["foot"]
    assert [step["post"]["words"] for step in out["steps"] if "action" in step.get("post", {})] == ["Fix the footer."] * 2
    assert _run_heads(out) == [SEEN, PUSHED]
    out = _ended(tmp_path, snapshot, ASK_URL, [
        SETTLE, *write, ["click", {"button": "Cancel", "cls": "re-open"}], END], api)
    back = _foots(out)[-1]
    assert "draft" not in back and "Answer for ddddddd" in back["buttons"]


FAILS_ONCE = [
    {"status": 502, "body": {"error": "github", "github_status": 502}},
    {"status": 502, "body": {"error": "github", "github_status": 401, "retry": True}},
]
TRY_AGAIN = ["click", {"button": "Try again"}]


@needs_node
@pytest.mark.parametrize("failure", FAILS_ONCE)
def test_the_run_page_reads_the_head_once_more_on_request(tmp_path: Path, failure: dict) -> None:
    api = {**SIGNED_IN, "/api/head": [failure, failure, {"status": 200, "body": {"head": SEEN}}],
           "/api/act": {"status": 201, "body": {}}}
    out = _ended(tmp_path, _hold_snapshot(tmp_path), ASK_URL, [
        SETTLE, ["poll", {}], SETTLE, END, TRY_AGAIN, SETTLE, END, TRY_AGAIN, SETTLE, END, PRESS, SETTLE], api)
    first, second, read = _foots(out)
    for failed in (first, second):
        assert "The dashboard could not read the PR head." in failed["foot"] and "Reopen" not in failed["foot"]
        assert failed["off"] == ["Merge OK"] and "Try again" in failed["buttons"]
    assert "Your answer is for commit ccccccc." in read["foot"] and "Try again" not in read["buttons"]
    assert out["asks"].count("/api/head") == 3, "one read for each press, and none for a poll"
    assert _run_heads(out) == [SEEN]


@needs_node
@pytest.mark.parametrize("failure", FAILS_ONCE)
def test_the_ticket_page_reads_the_head_once_more_on_request(tmp_path: Path, failure: dict) -> None:
    snapshot, ok = _held_snapshot(tmp_path), ["click", {"button": "Merge OK"}]
    out = _run_band(tmp_path, snapshot, _query(HELD_ADDRESS), [
        ["click", {"cls": "tb-wait"}], SETTLE, ok, TRY_AGAIN, SETTLE, ok, SETTLE,
    ], api={"/api/head": [failure, {"status": 200, "body": {"head": "a" * 40}}], "/api/act": {"status": 201, "body": {}}})
    assert {"click": ok[1], "disabled": True} in out["steps"]
    assert _run_heads(out) == ["a" * 40]


@needs_node
def test_the_ticket_page_does_not_answer_an_older_ask_until_the_new_commit_is_taken(tmp_path: Path) -> None:
    snapshot = _held_snapshot(tmp_path)
    ok = ["click", {"button": "Merge OK"}]
    out = _run_band(tmp_path, snapshot, _query(HELD_ADDRESS), [
        ["click", {"cls": "tb-wait"}], SETTLE, ok, SETTLE, ["click", {"button": "Answer for ddddddd"}], ok, SETTLE,
    ], api={"/api/head": {"status": 200, "body": {"head": PUSHED}}, "/api/act": {"status": 201, "body": {}}})
    assert [step["disabled"] for step in out["steps"] if step.get("click") == ok[1] and "disabled" in step] == [True]
    assert _run_heads(out) == [PUSHED]
