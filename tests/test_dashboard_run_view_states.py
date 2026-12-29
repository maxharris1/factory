from __future__ import annotations

from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_run_rail import TWIN_STATES, twin_views
from tests.test_dashboard_run_view import (
    ENDED, HARNESS, NO_STREAM, RUN, SIGNED_IN, THREAD, _finished_job, _frames, _job_snapshot, _session, _streamed,
)
from tests.test_dashboard_story import LIVE_ROW, RUNNING, STORY_IDS, _live_snapshot, _patched, _query
from tests.test_dashboard_ticket_view import HASH

RESIZING = _patched(HARNESS, [
    ("const steps = [];",
     "const steps = [];\n"
     "const resizers = [];\n"
     "global.ResizeObserver = class {\n"
     "  constructor(fn) { this.fn = fn; }\n"
     "  observe(node) { resizers.push({node, fn: this.fn}); }\n"
     "  disconnect() {}\n"
     "};"),
    ("    } else if (kind === 'scroll') {",
     "    } else if (kind === 'resize') {\n"
     "      const thread = find(ids.storyview, n => n.attrs.id === 'run-thread');\n"
     "      Object.assign(thread, arg);\n"
     "      resizers.filter(r => r.node === thread).forEach(r => r.fn([{target: thread}]));\n"
     "    } else if (kind === 'scroll') {"),
])


def _steps(tmp_path: Path, snapshot: dict, api: dict, actions: list, where: str = _query(RUNNING)) -> list[dict]:
    out = run_harness(tmp_path, RESIZING, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                      actions + [THREAD], where, tickets_json(snapshot), api)
    return out["steps"]


def _runs(tmp_path: Path, actions: list) -> list[dict]:
    steps = _steps(tmp_path, _job_snapshot(tmp_path), SIGNED_IN, actions)
    return [{**s["run"], **s["follow"]} for s in steps if "run" in s]


def _say(seq: int, ts: float) -> dict:
    return {"seq": seq, "ts": ts, "kind": "assistant", "text": f"said {seq}"}


def _said(seq: int) -> dict:
    return {"seq": str(seq), "cls": "rv-say", "text": [f"said {seq}"]}


T = 1800000000.0


@needs_node
def test_records_five_minutes_apart_get_a_quiet_divider_and_thirty_seconds_apart_do_not(tmp_path: Path) -> None:
    (run,) = _runs(tmp_path, [*_frames(_say(1, T), _say(2, T + 300), _say(3, T + 330)), RUN])
    assert run["rows"] == [_said(1), {"cls": "rv-quiet", "text": ["quiet for 5m"]}, _said(2), _said(3)]


@needs_node
def test_the_quiet_divider_never_opens_or_closes_the_thread(tmp_path: Path) -> None:
    tool = {"seq": 2, "ts": T + 200, "kind": "tool_start", "call_id": "c", "title": "command", "status": "running"}
    first, later = _runs(tmp_path, [*_frames(_say(1, T), tool), RUN, *_frames(_say(3, T + 210)), RUN])
    assert first["rows"] == [_said(1)], "no row after the gap yet, so no divider at the end"
    assert later["rows"] == [_said(1), {"cls": "rv-quiet", "text": ["quiet for 3m 20s"]}, _said(3)]


@needs_node
def test_a_resend_after_reconnect_adds_no_second_divider(tmp_path: Path) -> None:
    records = [_say(1, T), _say(2, T + 300)]
    (run,) = _runs(tmp_path, [*_frames(*records), ["error", 0], ["reopen", None], *_frames(*records), RUN])
    assert [r["cls"] for r in run["rows"]] == ["rv-say", "rv-quiet", "rv-say"]


@needs_node
def test_a_following_thread_repins_when_its_own_height_changes(tmp_path: Path) -> None:
    pinned, held = _runs(tmp_path, [
        ["frame", _say(1, T)], ["scroll", {"scrollHeight": 900, "clientHeight": 300, "scrollTop": 600}],
        ["resize", {"clientHeight": 180}], RUN,
        ["scroll", {"scrollTop": 0}], ["resize", {"clientHeight": 300}], RUN])
    assert pinned["top"] == 900 and pinned["pill"] is None, "the composer grew; the newest row stays in view"
    assert held["top"] == 0, "scrolled up, a resize does not move the thread"


@needs_node
def test_signed_out_reads_sign_in_to_read_this_run_with_the_github_button(tmp_path: Path) -> None:
    snapshot = _streamed(_live_snapshot(tmp_path, LIVE_ROW), True)
    steps = _steps(tmp_path, snapshot, _session(signed_in=False), [])
    assert steps[-1]["thread"] == {"text": "Sign in to read this run.Sign in with GitHub",
                                   "button": "Sign in with GitHub", "sources": 0}


@needs_node
@pytest.mark.parametrize(("has_stream", "actions", "text"), [
    (False, [], "No transcript was recorded for this run."),
    (True, [["error", 2], ["settle", None]], "This run's transcript was kept for 14 days and is gone."),
])
def test_a_finished_run_without_a_transcript_says_why(
    tmp_path: Path, has_stream: bool, actions: list, text: str,
) -> None:
    snapshot = _live_snapshot(tmp_path, LIVE_ROW)
    job = _finished_job(snapshot, has_stream)
    steps = _steps(tmp_path, snapshot, SIGNED_IN, actions, HASH + "&job=" + job)
    assert steps[-1]["thread"]["text"] == text + ENDED


TWIN_THREADS = {
    "queued": {"badge": "", "notice": NO_STREAM, "sources": []},
    "starting": {"badge": "LIVE", "notice": NO_STREAM, "sources": []},
    "live": {"badge": "LIVE", "notice": None, "sources": [["/api/jobs/<job>/stream", 1]]},
    "reconnecting": {"badge": "LIVE", "drop": "Stream dropped. Reconnecting from event 14…"},
    "finished": {"badge": "REPLAY", "notice": None, "sources": [["/api/jobs/<job>/stream", 2]]},
    "failed": {"badge": "REPLAY", "notice": None, "sources": [["/api/jobs/<job>/stream", 2]]},
    "expired": {"badge": "REPLAY", "notice": "This run's transcript was kept for 14 days and is gone."},
    "connecting": {"badge": "LIVE", "notice": None, "sources": [["/api/jobs/<job>/stream", 0]]},
}


@needs_node
@pytest.mark.parametrize("state", [*TWIN_STATES, "connecting"])
def test_local_and_cloud_twins_show_the_same_thread_in_every_state(tmp_path: Path, state: str) -> None:
    local, cloud = twin_views(tmp_path, HARNESS, state, [RUN, THREAD])
    assert local == cloud
    run = local[0]["run"]
    assert {key: run[key] for key in TWIN_THREADS[state]} == TWIN_THREADS[state]
    said = [row["text"] for row in run["rows"] if row["cls"] == "rv-say"]
    streamed = state in ("live", "reconnecting", "finished", "failed")
    assert said == ([["Reading the drawer code."], ["frame 14"]] if streamed else [])
