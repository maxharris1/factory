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
STOP = ["click", {"button": "Stop"}]
CONFIRM = ["click", {"button": "Confirm stop"}]
SETTLE = ["settle", None]
COMPOSER = _patched(HARNESS, [
    ("if (path === '/api/settings') steps.push({post:", "if (path === '/api/settings') steps.push({path, post:"),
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
        const visibleButtons = node => node.children.flatMap(n =>
          n.hidden || n.className === 'rr-sum' ? [] : n.tagName === 'button' ? [n] : visibleButtons(n));
        const buttons = visibleButtons(pick({id: 'run-head'}));
        const toggle = buttons.find(n => n.hasAttribute('aria-pressed'));
        steps.push({buttons: buttons.map(n => n.textContent), focus: document.activeElement?.textContent,
          pressed: toggle?.getAttribute('aria-pressed'), disabled: !!toggle?.disabled,
          composer: box.children.length ? {
            value: text?.value, focus: text === document.activeElement, output: box.textContent,
            waiting: text?.disabled && text.getAttribute('placeholder'),
            disabled: pin?.disabled, title: pin?.title || pin?.parentNode.title
          } : null});
      }
    } else if (kind === 'escape') {
      fire(document.activeElement, 'keydown', {key: 'Escape'});
    } else if (kind === 'run') {"""),
])


def _drive(tmp_path: Path, actions: list, *, session=APPROVER, finished=False, status=202, answer=None,
           snapshot=None, **row) -> dict:
    snapshot = snapshot or _job_snapshot(tmp_path)
    _running(snapshot).update({"stoppable": True, "steerable": True, **row})
    where = HASH + "&job=" + _finished_job(snapshot, True) if finished else _query(RUNNING)
    reply = {"status": status, "body": answer or {"status": "queued", "pinned": False}}
    api = {**session, STEER: reply, "/api/settings": reply}
    return run_harness(tmp_path, COMPOSER, render_static_assets(snapshot)["app.js"], snapshot, "story",
                       STORY_IDS, actions, where, tickets_json(snapshot), api)


def _read(out: dict) -> list:
    return [s["composer"] for s in out["steps"] if "composer" in s]


def _controls(out: dict) -> list:
    return [s for s in out["steps"] if "buttons" in s]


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
    assert queued == [["you", "queued", first]]
    assert delivered == [["qa-approver", "delivered", first], ["you", "queued", second]]
    assert rejected == [delivered[0], ["qa-approver", "not delivered", "fixture", second]]


def test_composer_keeps_draft_and_focus_across_polls_then_gives_way_to_the_footer_on_end(tmp_path: Path) -> None:
    out = _drive(tmp_path, [["type", {"text": "draft"}], *[["poll", {}]] * 5, READ, ["end", None], READ,
                            ["poll", {}], READ])
    draft, ended, polled = _read(out)
    assert draft["value"] == "draft" and draft["focus"]
    for footer in (ended, polled):
        assert "value" not in footer and footer["output"].startswith("Next:")


@pytest.mark.parametrize("options", [
    {"session": _session(signed_in=False)},
    {"session": _session(signed_in=True, login="viewer", steer=False)},
    {"finished": True},
    {"stoppable": False},
])
def test_steering_requires_a_live_job_and_steering_access(tmp_path: Path, options: dict) -> None:
    out = _drive(tmp_path, [READ], **options)
    (box,) = _read(out)
    assert box is None or "value" not in box, "no message box"
    assert _controls(out)[0]["buttons"] == []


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


@pytest.mark.parametrize("retry", [False, True])
def test_a_pin_github_refuses_twice_offers_a_sign_in_and_a_passing_401_does_not(tmp_path: Path, retry: bool) -> None:
    out = _drive(tmp_path, [READ, *_send("Pin this", True), READ],
                 answer={"status": "queued", "pinned": False, "pin_error": "github", "github_status": 401,
                         **({"retry": True} if retry else {})})
    before, after = _read(out)
    assert not before["disabled"]
    assert _posts(out)[0]["post"] == {"op": "nudge", "text": "Pin this", "pin_to_pr": True}
    page = out["html"]["storyview"]
    assert ("Sign in with GitHub" in page) is not retry
    assert ("The message is queued, but it was not pinned: your GitHub sign-in has ended." in page) is not retry
    assert (after is not None and "Pin failed: github" in after["output"]) is retry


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


def test_stop_confirmation_survives_a_poll_and_cancel_or_escape_restores_focus(tmp_path: Path) -> None:
    out = _drive(tmp_path, [STOP, ["poll", {}], READ, ["escape", None], READ,
                            STOP, ["click", {"button": "Cancel"}], READ])
    confirming, escaped, cancelled = _controls(out)
    assert confirming["buttons"] == ["Pause", "Confirm stop", "Cancel"] and confirming["focus"] == "Cancel"
    for idle in (escaped, cancelled):
        assert idle["buttons"] == ["Pause", "Stop"] and idle["focus"] == "Stop"
    assert not _posts(out)


def test_end_drops_an_open_stop_confirmation_and_controls_stay_gone(tmp_path: Path) -> None:
    out = _drive(tmp_path, [STOP, ["end", None], READ, ["poll", {}], READ])
    assert [s["buttons"] for s in _controls(out)] == [[], []]
    assert not _posts(out)


@pytest.mark.parametrize(("reason", "line"), [
    ("claude-no-stream", "Claude started without a live pipe"),
    ("no-spool", "Steering is off on this factory"),
    ("telemetry-off", "This run is not recorded"),
    ("unsupported-harness", "This agent takes no nudges"),
    ("codex-refusal", "Codex started in a mode it cannot be steered in"),
    ("no-factory-root", "The device has no factory checkout"),
])
def test_unsteerable_job_explains_why_and_stops_via_settings(tmp_path: Path, reason: str, line: str) -> None:
    out = _drive(tmp_path, [READ, STOP, CONFIRM, SETTLE], steerable=False, steer_reason=reason,
                 telemetry={"has_stream": reason != "telemetry-off"})
    (before,) = _controls(out)
    assert before["composer"]["output"] == line
    assert before["buttons"] == ["Pause", "Stop"] and before["disabled"]
    assert _posts(out) == [{"path": "/api/settings", "method": "POST", "csrf": "x",
                            "post": {"target": "job", "op": "stop", "job_id": JOB}}]


@pytest.mark.parametrize("options", [
    {"telemetry": {"has_stream": False}},
    {"session": _session(signed_in=True, login="qa-approver", csrf="x", steer=True, replay=False)},
])
def test_steerable_job_without_a_stream_replaces_only_the_composer(tmp_path: Path, options: dict) -> None:
    out = _drive(tmp_path, [READ, ["poll", {}], READ], **options)
    for box in _read(out):
        assert "value" not in box and box["output"] == "This run has no live pipe to nudge"
    for state in _controls(out):
        assert state["buttons"] == ["Pause", "Stop"] and not state["disabled"]


def test_waiting_for_the_runner_disables_input_and_pause(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    ready = {**_running(snapshot), "stoppable": True, "steerable": True}
    out = _drive(tmp_path, [READ, ["poll", {"running": [ready]}], READ, *_send("Ready")],
                 snapshot=snapshot, steerable=None, telemetry=None)
    before, after = _controls(out)
    assert before["composer"]["waiting"] == "Waiting for the runner"
    assert before["buttons"] == ["Pause", "Stop"] and before["disabled"]
    assert not after["disabled"]
    assert _posts(out)[0]["post"] == {"op": "nudge", "text": "Ready"}


def test_pause_and_resume_use_steer_and_stop_parks_the_ticket_through_settings(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    row = {**_running(snapshot), "stoppable": True, "steerable": True}
    row["telemetry"] = {**row["telemetry"], "attention": {"paused": True}}
    out = _drive(tmp_path, [READ, ["click", {"button": "Pause"}], SETTLE, READ, ["poll", {"running": [row]}],
                            READ, ["click", {"button": "Resume"}], SETTLE, READ, STOP, CONFIRM, SETTLE],
                 snapshot=snapshot)
    assert [(s["buttons"], s["pressed"]) for s in _controls(out)] == [
        (["Pause", "Stop"], "false"), (["Pause", "Stop"], "false"),
        (["Resume", "Stop"], "true"), (["Resume", "Stop"], "true"),
    ]
    steered = [{"path": STEER, "method": "POST", "csrf": "x", "post": {"op": op}} for op in ("pause", "resume")]
    assert _posts(out) == [*steered, {"path": "/api/settings", "method": "POST", "csrf": "x",
                                      "post": {"target": "job", "op": "stop", "job_id": JOB}}]


def test_a_settled_nudge_after_a_quiet_gap_gets_the_divider_before_it(tmp_path: Path) -> None:
    say = {"kind": "assistant", "text": "said"}
    steer = {"kind": "steer", "actor": "qa-approver", "op": "nudge", "text": "Check the cap.", "status": "delivered"}
    out = _drive(tmp_path, [
        ["frame", {**say, "seq": 1, "ts": 1000}], *_send("Check the cap."),
        ["frame", {**steer, "seq": 2, "ts": 1300}], ["frame", {**say, "seq": 3, "ts": 1330}], RUN,
    ])
    (run,) = [s["run"] for s in out["steps"] if "run" in s]
    assert [r["cls"] for r in run["rows"]] == ["rv-say", "rv-quiet", "rv-steer", "rv-say"]
    assert run["rows"][1]["text"] == ["quiet for 5m"]


@pytest.mark.parametrize("drop, reopen", [([], []), ([["error", 0]], [["reopen", None]])], ids=["live", "reconnect"])
def test_a_nudge_settled_after_later_records_takes_its_stream_place_below_the_divider(
        tmp_path: Path, drop: list, reopen: list) -> None:
    say = {"kind": "assistant", "text": "said"}
    steer = {"kind": "steer", "actor": "qa-approver", "op": "nudge", "text": "Check the cap.", "status": "delivered"}
    out = _drive(tmp_path, [
        ["frame", {**say, "seq": 1, "ts": 1000}], *drop, *_send("Check the cap."), *reopen,
        ["frame", {**say, "seq": 2, "ts": 1030}], ["frame", {**steer, "seq": 3, "ts": 1330}],
        ["frame", {**say, "seq": 4, "ts": 1360}], RUN,
    ])
    (run,) = [s["run"] for s in out["steps"] if "run" in s]
    assert [r["cls"] for r in run["rows"]] == ["rv-say", "rv-say", "rv-quiet", "rv-steer", "rv-say"]
    assert run["rows"][2]["text"] == ["quiet for 5m"]
