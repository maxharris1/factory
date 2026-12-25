"""A comment GitHub accepted must never be reported as not posted when only the answer was lost."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.dashboard_test_support import needs_node
from tests.test_dashboard_http import (  # noqa: F401
    HEAD, act, act_client, actions_site, audit, fake_github, serve_actions, site,
)
from tests.test_dashboard_inbox import (  # noqa: F401
    ACT_URL, HEAD_OK, OPEN_BULK, SESSION, _bulk, _now, _results, _sole, _waiting, repeats, seeded,
)
from tests.test_dashboard_qa_run_actions import _click, _held
from tests.test_dashboard_story import HOLD_AT_SHIP, _eligible, _hold_run, _reads, _state_api

UNSURE = "No confirmation came back, so this may have been posted. Check GitHub before you send it again."
NOT_YOU = "GitHub posted this, but not as you, and your sign-in has ended."
NOTHING = "Nothing was posted"
SEE_IT = 'href="https://github.com/acme/app/issues/7"'


def _toast(tmp_path: Path, seeded: dict, status: int, body: dict) -> str:  # noqa: F811
    snapshot = _sole(seeded, _waiting(seeded["tickets"][0], "awaiting-ok", comment_id=None, actions=("ok",)))
    out = _now(tmp_path, snapshot, SESSION | HEAD_OK | {ACT_URL: {"status": status, "body": body}}, "ok")
    return out["html"]["in-toast"]


@needs_node
@pytest.mark.parametrize("lost", ["cut", "unreadable"])
def test_an_approval_whose_answer_was_lost_is_unconfirmed_and_links_the_pr(
    tmp_path: Path, seeded: dict, act_client, fake_github, lost: str  # noqa: F811
) -> None:
    if lost == "cut":
        fake_github.cut = r"POST /repos/[^/]+/[^/]+/issues/\d+/comments"
    else:
        fake_github.comment_fields = {"html_url": None}
    status, body = act(act_client, "12", "ok", head=HEAD)
    assert len(fake_github.posts) == 1  # GitHub has the approval
    assert (status, body) == (502, {"error": "github", "github_status": 201})
    toast = _toast(tmp_path, seeded, status, body)
    assert UNSURE in toast and NOTHING not in toast and "refused" not in toast
    assert SEE_IT in toast


@needs_node
def test_an_answer_github_posted_as_someone_else_is_not_called_unposted(
    tmp_path: Path, seeded: dict, act_client, fake_github  # noqa: F811
) -> None:
    fake_github.comment_fields = {"user": {"login": "someone-else"}}
    status, body = act(act_client, "12", "ok", head=HEAD)
    assert len(fake_github.posts) == 1
    assert (status, body) == (502, {"error": "wrong-author"})
    toast = _toast(tmp_path, seeded, status, body)
    assert NOT_YOU in toast and NOTHING not in toast and SEE_IT in toast


UNCONFIRMED = [
    (502, {"error": "github", "github_status": 0}, True),
    (502, {"error": "github", "github_status": 504}, True),
    (502, {"error": "github", "github_status": 403}, False),
    (502, {"error": "github", "github_status": 503, "sent": False}, False),
    (502, {"error": "github", "github_status": 0, "sent": False}, False),
    (502, {"error": "github", "github_status": 503, "sent": True}, True),
    (502, {}, True),
    (500, {"error": "session-store"}, True),
    (500, {"error": "spool"}, False),
    (503, {"error": "snapshot-unavailable"}, False),
]


@needs_node
@pytest.mark.parametrize(("status", "body", "unsure"), UNCONFIRMED)
def test_only_a_refusal_says_nothing_was_posted(
    tmp_path: Path, seeded: dict, status: int, body: dict, unsure: bool  # noqa: F811
) -> None:
    toast = _toast(tmp_path, seeded, status, body)
    assert (UNSURE in toast, NOTHING in toast) == (unsure, not unsure)
    assert "HTTP 0" not in toast
    assert ("The dashboard could not read this from GitHub" in toast) is (body.get("sent") is False)


@needs_node
@pytest.mark.parametrize(("status", "body", "said"), [
    (502, {"error": "github", "github_status": 201}, UNSURE),
    (502, {}, UNSURE),
    (502, {"error": "github", "github_status": 503, "sent": False}, NOTHING),
])
def test_the_qa_run_page_does_not_call_a_lost_answer_unposted(tmp_path: Path, status: int, body: dict,
                                                             said: str) -> None:
    _, done = _held(tmp_path, then=(_click("Merge OK"),), act={"status": status, "body": body})
    assert (UNSURE in done["sign"]["text"], NOTHING in done["sign"]["text"]) == (said is UNSURE, said is NOTHING)


@needs_node
def test_an_answer_posted_as_someone_else_ends_the_sign_in_on_the_qa_run_page(tmp_path: Path) -> None:
    _, done = _held(tmp_path, then=(_click("Merge OK"),), act={"status": 502, "body": {"error": "wrong-author"}})
    assert NOT_YOU in done["view"] and NOTHING not in done["view"]
    assert "Sign in with GitHub" in done["view"] and done["sign"] is None


@needs_node
def test_a_lost_group_pass_is_unconfirmed(tmp_path: Path, repeats: dict) -> None:  # noqa: F811
    out = _bulk(tmp_path, repeats, SESSION, [["run", [OPEN_BULK[1][0], "pass"]], ["settle", None],
                                             ["button", "Send to all 3"], ["settle", None]])
    assert _results(out["html"]["in-card"]) == ["not confirmed: the driver may already have it"] * 3


@needs_node
@pytest.mark.parametrize(("code", "said"), [
    (503, "GitHub answered 503. Nothing was changed."),
    (0, "GitHub could not complete this hold request. Nothing was changed."),
])
def test_a_hold_that_failed_before_anything_was_written_says_nothing_was_changed(
    tmp_path: Path, code: int, said: str
) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["defer-label", None], ["click", {"cls": "st-hold"}],
        ["reply-label", {"status": 502, "body": {"error": "github", "github_status": code, "sent": False}}],
        ["read-hold", None],
    ], _state_api(False))
    (failed,) = _reads(out)
    assert failed["status"] == said


@needs_node
def test_a_hold_label_whose_answer_was_lost_is_not_called_unchanged(tmp_path: Path) -> None:
    out = _hold_run(tmp_path, _eligible(tmp_path), [
        ["defer-label", None], ["click", {"cls": "st-hold"}],
        ["reply-label", {"status": 502, "body": {"error": "github", "github_status": 200}}], ["read-hold", None],
    ], _state_api(False))
    (lost,) = _reads(out)
    assert lost["label"] == HOLD_AT_SHIP and lost["disabled"] is None
    assert "this may have gone through" in lost["status"] and "Nothing was changed" not in lost["status"]
