from contextlib import closing
from pathlib import Path

import pytest

from lib import telemetry
from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_run_steer import (
    APPROVER,
    COMPOSER,
    CONFIRM,
    READ,
    SEND,
    SETTLE,
    STEER,
    STOP,
    _controls,
    _posts,
    _read,
    _send,
)
from tests.test_dashboard_run_view import JOB, RUN, _finished_job, _job_snapshot, _running
from tests.test_dashboard_story import RUNNING, STORY_IDS, _patched, _query
from tests.test_dashboard_ticket_view import HASH

pytestmark = needs_node

HARNESS = _patched(COMPOSER, [
    (
        "        steps.push({buttons: buttons.map(n => n.textContent), focus: document.activeElement?.textContent,\n"
        "          pressed: toggle?.getAttribute('aria-pressed'), disabled: !!toggle?.disabled,\n"
        "          composer: box.children.length ? {\n"
        "            value: text?.value, focus: text === document.activeElement, output: box.textContent,\n"
        "            waiting: text?.disabled && text.getAttribute('placeholder'),\n"
        "            disabled: pin?.disabled, title: pin?.title || pin?.parentNode.title\n"
        "          } : null});",
        "        const controls = find(pick({id: 'run-head'}), n => n.className.split(' ').includes('rv-controls'));\n"
        "        const visibleText = node => !node || node.hidden ? '' : node.children.length\n"
        "          ? node._text + node.children.map(visibleText).join(' ') : node._text;\n"
        "        const result = controls && find(controls, n => n.className.split(' ').includes('rv-result'));\n"
        "        const confirmText = controls && find(controls, n => n.className.split(' ').includes('rv-confirm-text'));\n"
        "        steps.push({buttons: buttons.map(n => n.textContent),\n"
        "          buttonClasses: buttons.map(n => n.className),\n"
        "          focus: document.activeElement?.textContent,\n"
        "          pressed: toggle?.getAttribute('aria-pressed'), disabled: !!toggle?.disabled,\n"
        "          result: result ? result.textContent : '',\n"
        "          confirmText: confirmText && !confirmText.hidden && !confirmText.parentNode?.hidden\n"
        "            ? confirmText.textContent : null,\n"
        "          controlsText: visibleText(controls).trim(),\n"
        "          composer: box.children.length ? {\n"
        "            value: text?.value, focus: text === document.activeElement, output: box.textContent,\n"
        "            placeholder: text?.getAttribute('placeholder') || null,\n"
        "            waiting: text?.disabled && text.getAttribute('placeholder'),\n"
        "            disabled: pin?.disabled, title: pin?.title || pin?.parentNode.title\n"
        "          } : null});",
    ),
    (
        "      const rows = walk(thread, n => n.tagName === 'li').map(n => ({seq: n.attrs['data-seq'], cls: n.className,\n"
        "        text: leaves(n)}));",
        "      const rows = walk(thread, n => n.tagName === 'li').map(n => ({\n"
        "        seq: n.attrs['data-seq'], cls: n.className, text: leaves(n),\n"
        "        chip: (() => { const c = find(n, x => x.className.split(' ').includes('chip'));\n"
        "          return c ? {text: c.textContent, cls: c.className} : null; })(),\n"
        "      }));",
    ),
])


def _drive(tmp_path: Path, actions: list, *, session=APPROVER, finished=False, status=202, answer=None,
           snapshot=None, **row) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    snapshot = snapshot or _job_snapshot(tmp_path)
    _running(snapshot).update({"stoppable": True, "steerable": True, **row})
    where = HASH + "&job=" + _finished_job(snapshot, True) if finished else _query(RUNNING)
    reply = {"status": status, "body": answer or {"status": "queued", "pinned": False}}
    api = {**session, STEER: reply, "/api/settings": reply}
    return run_harness(tmp_path, HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "story",
                       STORY_IDS, actions, where, tickets_json(snapshot), api)


@pytest.mark.parametrize("status", ["rejected", "failed"])
def test_rejected_or_failed_nudge_shows_red_not_delivered_and_restores_input(
    tmp_path: Path, status: str,
) -> None:
    steer = {"kind": "steer", "actor": "qa-approver", "op": "nudge"}
    out = _drive(tmp_path, [
        *_send("Second."), READ,
        ["frame", {**steer, "seq": 1, "text": "Second.", "status": status, "reason": "session not ready"}],
        READ, RUN,
    ])
    queued_box, after_box = _read(out)
    assert queued_box["value"] == ""
    assert after_box["value"] == "Second."
    (row,) = out["steps"][-1]["run"]["rows"]
    assert row["text"] == ["qa-approver", "not delivered", "session not ready", "Second."]
    assert row["chip"] == {"text": "not delivered", "cls": "chip bad"}


def test_rejected_nudge_restores_full_draft_from_clipped_preview(tmp_path: Path) -> None:
    draft = "実行結果を確認してください。" * 100
    with closing(telemetry.EventLog(tmp_path / "stream.jsonl", log=lambda _: None)) as log:
        preview = telemetry.Replay(log, telemetry.Scrubber({})).preview(draft)
    assert len(preview) == 1365
    out = _drive(tmp_path, [
        *_send(draft), READ,
        ["frame", {"kind": "steer", "seq": 1, "actor": "qa-approver", "op": "nudge",
                   "text": preview, "status": "rejected"}], READ, RUN,
    ])
    queued, rejected = _read(out)
    rows = out["steps"][-1]["run"]["rows"]
    assert queued["value"] == ""
    assert (len(rows), len(rejected["value"])) == (1, len(draft))
    assert rejected["value"] == draft
    assert rows[0]["text"] == ["qa-approver", "not delivered", preview]


def test_rejected_nudge_keeps_a_newer_draft_and_handles_frame_before_post_reply(tmp_path: Path) -> None:
    steer = {"kind": "steer", "actor": "qa-approver", "op": "nudge", "status": "rejected", "reason": "busy"}
    out = _drive(tmp_path, [
        *_send("First."), ["type", {"text": "New draft"}],
        ["frame", {**steer, "seq": 1, "text": "First."}], READ,
        ["type", {"text": "Race."}], SEND,
        ["frame", {**steer, "seq": 2, "text": "Race."}], SETTLE, READ,
    ])
    kept_draft, race_kept = _read(out)
    assert kept_draft["value"] == "New draft"
    assert race_kept["value"] == "Race."


def test_queued_nudge_from_signed_in_login_renders_you_while_others_keep_actor(tmp_path: Path) -> None:
    out = _drive(tmp_path, [
        *_send("Check the cap."), RUN,
        ["frame", {"kind": "steer", "seq": 1, "actor": "other-user", "op": "nudge",
                   "text": "Hold on.", "status": "queued"}],
        ["frame", {"kind": "steer", "seq": 2, "actor": "qa-approver", "op": "nudge",
                   "text": "Check the cap.", "status": "delivered"}],
        ["frame", {"kind": "steer", "seq": 3, "actor": "qa-approver", "op": "pause",
                   "status": "queued"}],
        RUN,
    ])
    queued_run, settled_run = [s["run"]["rows"] for s in out["steps"] if "run" in s]
    assert [r["text"] for r in queued_run] == [["you", "queued", "Check the cap."]]
    assert [r["text"] for r in settled_run] == [
        ["other-user", "queued", "Hold on."],
        ["qa-approver", "delivered", "Check the cap."],
        ["qa-approver asked to pause · queued"],
    ]


def test_stop_confirmation_shows_inbox_line_and_only_stop_is_red(tmp_path: Path) -> None:
    out = _drive(tmp_path, [READ, STOP, READ, ["click", {"button": "Cancel"}], READ])
    idle, confirming, cancelled = _controls(out)
    assert idle["confirmText"] is None
    assert idle["buttons"] == ["Pause", "Stop"]
    assert idle["buttonClasses"] == ["rv-toggle", "rv-stop"]
    assert confirming["confirmText"] == "Stop this run? The ticket lands in your Inbox."
    assert confirming["buttons"] == ["Pause", "Confirm stop", "Cancel"]
    assert confirming["buttonClasses"] == ["rv-toggle", "rv-stop", "rv-cancel"]
    assert confirming["focus"] == "Cancel"
    assert cancelled["confirmText"] is None
    assert cancelled["buttons"] == ["Pause", "Stop"]


def test_composer_placeholder_uses_harness_name(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    _running(snapshot)["exposure"] = {"harness": "codex"}
    out = _drive(tmp_path, [READ], snapshot=snapshot, recipient="codex-bot")
    assert _read(out)[0]["placeholder"] == "Nudge codex"


@pytest.mark.parametrize("frame_first", [True, False])
def test_rejected_pause_stays_clear_after_poll(tmp_path: Path, frame_first: bool) -> None:
    rejection = ["frame", {"kind": "steer", "seq": 1, "actor": "qa-approver", "op": "pause", "status": "rejected"}]
    replies = [rejection, SETTLE] if frame_first else [SETTLE, rejection]
    out = _drive(tmp_path, [
        ["click", {"button": "Pause"}], *replies, READ, ["poll", {}], READ,
    ])
    assert [s["post"] for s in _posts(out)] == [{"op": "pause"}]
    assert [s["result"] for s in _controls(out)] == ["", ""]


def test_another_actors_rejected_pause_does_not_clear_our_request(tmp_path: Path) -> None:
    rejection = {"kind": "steer", "actor": "other-user", "op": "pause", "status": "rejected"}
    out = _drive(tmp_path, [
        ["click", {"button": "Pause"}], ["frame", {**rejection, "seq": 1}], SETTLE, READ,
        ["frame", {**rejection, "seq": 2}], READ,
    ])
    assert [s["result"] for s in _controls(out)] == ["pause queued", "pause queued"]


def test_stale_queued_status_clears_when_telemetry_or_stream_settles(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    paused_row = {**_running(snapshot), "stoppable": True, "steerable": True}
    paused_row["telemetry"] = {**paused_row["telemetry"], "attention": {"paused": True}}
    resumed_row = {**paused_row, "telemetry": {**paused_row["telemetry"], "attention": {"paused": False}}}
    out = _drive(tmp_path, [
        ["click", {"button": "Pause"}], SETTLE, READ,
        ["poll", {"running": [paused_row]}], READ,
        ["click", {"button": "Resume"}], SETTLE, READ,
        ["poll", {"running": [resumed_row]}], READ,
        STOP, CONFIRM, SETTLE, READ,
        ["frame", {"kind": "steer", "seq": 1, "actor": "qa-approver", "op": "stop", "status": "rejected"}], READ,
    ], snapshot=snapshot)
    results = [s["result"] for s in _controls(out)]
    assert results == ["pause queued", "", "resume queued", "", "stop queued", ""]


@pytest.mark.parametrize(("result", "error", "shown"), [
    ("applied", None, "stopping"),
    ("refused", "too-late", "too late"),
    ("refused", "no-orch-db", "error: no-orch-db"),
])
def test_a_queued_stop_shows_what_the_settings_queue_did(
    tmp_path: Path, result: str, error: str | None, shown: str,
) -> None:
    row = {"target": "job", "field": "stop", "result": result, "error": error}
    out = _drive(tmp_path, [
        STOP, CONFIRM, SETTLE, READ,
        ["poll", {"settings": {"results": [{**row, "id": "another-request"}]}}], READ,
        ["poll", {"settings": {"results": [{**row, "id": "stop-1"}]}}], READ,
    ], answer={"id": "stop-1"})
    assert [s["result"] for s in _controls(out)] == ["stop queued", "stop queued", shown]


def test_stop_without_a_settings_queue_says_the_run_goes_on(tmp_path: Path) -> None:
    out = _drive(tmp_path, [STOP, CONFIRM, SETTLE, READ], status=404, answer={"error": "not-found"})
    (state,) = _controls(out)
    assert state["result"] == "Not stopped: this dashboard has no settings queue"
    assert state["buttons"] == ["Pause", "Stop"]


@pytest.mark.parametrize(("steerable", "actions", "expected_path"), [
    (None, [["error", 2], SETTLE, READ, ["poll", {}], READ, STOP, CONFIRM, SETTLE], "/api/settings"),
    (True, [["error", 2], SETTLE, READ, ["poll", {}], READ, STOP, CONFIRM, SETTLE], "/api/settings"),
])
def test_running_job_with_404_stream_keeps_controls_and_replaces_composer(
    tmp_path: Path, steerable: bool | None, actions: list, expected_path: str,
) -> None:
    out = _drive(tmp_path, actions, steerable=steerable)
    immediate, after_poll = _controls(out)
    for state in (immediate, after_poll):
        assert state["buttons"] == ["Pause", "Stop"]
        assert state["disabled"] is (steerable is not True)
        assert state["composer"]["output"] == "This run has no live pipe to nudge"
        assert "value" not in state["composer"]
    assert len(_posts(out)) == 1
    assert _posts(out)[0]["path"] == expected_path


def test_running_job_without_recorded_stream_keeps_controls_and_stops_via_settings(tmp_path: Path) -> None:
    out = _drive(tmp_path, [READ, STOP, CONFIRM, SETTLE], steerable=None, telemetry={"has_stream": False})
    (state,) = _controls(out)
    assert state["buttons"] == ["Pause", "Stop"] and state["disabled"]
    assert state["composer"]["output"] == "This run has no live pipe to nudge"
    assert _posts(out) == [{"path": "/api/settings", "method": "POST", "csrf": "x",
                            "post": {"target": "job", "op": "stop", "job_id": JOB}}]


def test_finished_job_renders_no_controls_and_rejected_stop_keeps_rejected_chip(tmp_path: Path) -> None:
    ended = _drive(tmp_path / "ended", [READ], finished=True)
    assert _controls(ended)[0]["buttons"] == []
    live = _drive(tmp_path / "live", [
        ["frame", {"kind": "steer", "seq": 1, "actor": "qa-approver", "op": "stop", "status": "rejected"}], RUN,
    ])
    (row,) = live["steps"][-1]["run"]["rows"]
    assert row["text"] == ["qa-approver asked to stop · rejected"]
    assert row["chip"] is None
