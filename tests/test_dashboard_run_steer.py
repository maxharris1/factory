from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_run_view import HARNESS, JOB, RUN, _finished_job, _job_snapshot, _running, _session
from tests.test_dashboard_story import RUNNING, STORY_IDS, _patched, _query
from tests.test_dashboard_ticket_view import HASH

pytestmark = needs_node
STEER = f"/api/jobs/{JOB}/steer"
APPROVER = _session(signed_in=True, login="qa-approver", csrf="x", steer=True)
READ = ["composer", None]
SEND = ["click", {"button": "Send"}]
SETTLE = ["settle", None]
COMPOSER = _patched(HARNESS, [
    ("    if (path !== '/api/session') asks.push(url);",
     "    asks.push(url);\n"
     "    if (path.endsWith('/steer')) steps.push({post: JSON.parse(opts.body), method: opts.method,\n"
     "      csrf: opts.headers['X-Factory-CSRF'], path});"),
    ("    } else if (kind === 'run') {", """
    } else if (kind === 'composer' || kind === 'type') {
      const box = pick({id: 'run-composer'});
      const text = find(box, n => n.tagName === 'textarea');
      const pin = find(box, n => n.attrs.type === 'checkbox');
      if (kind === 'type') {
        text.focus();
        text.value = arg.text;
        fire(text, 'input');
        if (arg.pin) pin.checked = true;
      } else {
        steps.push({composer: box.children.length ? {
          value: text.value, focus: text === document.activeElement, output: box.textContent,
          disabled: pin.disabled, title: pin.title || pin.parentNode.title
        } : null});
      }
    } else if (kind === 'run') {"""),
])


def _drive(tmp_path: Path, actions: list, *, session=APPROVER, finished=False, status=202, answer=None, **row) -> dict:
    snapshot = _job_snapshot(tmp_path)
    _running(snapshot).update({"stoppable": True, "steerable": True, **row})
    where = HASH + "&job=" + _finished_job(snapshot, True) if finished else _query(RUNNING)
    api = {**session, STEER: {"status": status, "body": answer or {"status": "queued", "pinned": False}}}
    return run_harness(tmp_path, COMPOSER, render_static_assets(snapshot)["app.js"], snapshot, "story",
                       STORY_IDS, actions, where, tickets_json(snapshot), api)


def _read(out: dict) -> list:
    return [s["composer"] for s in out["steps"] if "composer" in s]


def _posts(out: dict) -> list:
    return [s for s in out["steps"] if "post" in s]


def _send(text: str, pin: bool = False) -> list:
    return [["type", {"text": text, "pin": pin}], SEND, SETTLE]


def test_nudges_queue_then_show_the_stream_outcome_once(tmp_path: Path) -> None:
    first, second = "Check the cap.", "Second."
    steer = {"kind": "steer", "actor": "qa-approver", "op": "nudge"}
    out = _drive(tmp_path, [
        *_send(first), READ, RUN, *_send(second),
        ["frame", {**steer, "seq": 1, "text": first, "status": "delivered"}], RUN,
        ["frame", {**steer, "seq": 2, "text": second, "status": "rejected", "reason": "fixture"}], RUN,
    ])
    assert _posts(out) == [{"path": STEER, "method": "POST", "csrf": "x", "post": {"op": "nudge", "text": text}}
                           for text in (first, second)]
    assert _read(out)[0]["value"] == ""
    queued, delivered, rejected = [[r["text"] for r in s["run"]["rows"]] for s in out["steps"] if "run" in s]
    assert queued == [["qa-approver", "queued", first]]
    assert delivered == [["qa-approver", "delivered", first], ["qa-approver", "queued", second]]
    assert rejected == [delivered[0], ["qa-approver", "rejected", "fixture", second]]


def test_composer_keeps_draft_and_focus_across_polls_then_disappears_on_end(tmp_path: Path) -> None:
    out = _drive(tmp_path, [["type", {"text": "draft"}], *[["poll", {}]] * 5, READ, ["end", None], READ,
                            ["poll", {}], READ])
    draft, ended, polled = _read(out)
    assert draft["value"] == "draft" and draft["focus"]
    assert ended is polled is None


@pytest.mark.parametrize("options", [
    {"session": _session(signed_in=False)},
    {"session": _session(signed_in=True, login="viewer", steer=False)},
    {"finished": True},
    {"stoppable": False},
])
def test_composer_requires_a_live_job_and_steering_access(tmp_path: Path, options: dict) -> None:
    assert _read(_drive(tmp_path, [READ], **options)) == [None]


def test_composer_blocks_blank_messages_and_disables_pin_without_a_target(tmp_path: Path) -> None:
    out = _drive(tmp_path, [*_send("  "), READ], pr=None, source=None)
    (box,) = _read(out)
    assert "Write a message first" in box["output"] and not _posts(out)
    assert box["disabled"] and box["title"] == "This ticket has no GitHub issue or PR"


def test_composer_keeps_a_refused_message_and_shows_the_reason(tmp_path: Path) -> None:
    out = _drive(tmp_path, [*_send("/ok"), READ, RUN], status=400, answer={"error": "reserved-body"})
    (box,) = _read(out)
    assert box["value"] == "/ok" and "reserved-body" in box["output"]
    assert out["steps"][-1]["run"]["rows"] == []


def test_composer_requests_a_pin_and_refreshes_the_session_on_github_401(tmp_path: Path) -> None:
    out = _drive(tmp_path, [READ, *_send("Pin this", True), READ],
                 answer={"status": "queued", "pinned": False, "pin_error": "github", "github_status": 401})
    before, after = _read(out)
    assert not before["disabled"] and "github" in after["output"]
    assert _posts(out)[0]["post"] == {"op": "nudge", "text": "Pin this", "pin_to_pr": True}
    assert out["asks"][-2:] == [STEER, "/api/session"]


def test_delivery_before_the_post_reply_keeps_the_next_draft_and_one_block(tmp_path: Path) -> None:
    record = {"kind": "steer", "actor": "qa-approver", "op": "nudge", "status": "delivered", "text": "Try again"}
    out = _drive(tmp_path, [
        ["type", {"text": "Try\nagain"}], SEND, ["type", {"text": "next draft"}],
        ["frame", {**record, "seq": 1, "text": "From another tab"}],
        ["frame", {**record, "seq": 2}], SETTLE, READ, RUN,
    ])
    assert _read(out)[0]["value"] == "next draft"
    assert [r["text"] for r in out["steps"][-1]["run"]["rows"]] == [
        ["qa-approver", "delivered", "From another tab"], ["qa-approver", "delivered", "Try again"],
    ]
