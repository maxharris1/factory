from __future__ import annotations

import copy
from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_floor import EVENT_SOURCE
from tests.test_dashboard_story import LIVE_ROW, RUNNING, STORY_HARNESS, STORY_IDS, _live_snapshot, _patched, _query
from tests.test_dashboard_ticket_view import HASH, _with_ids

SIGN_IN = "Read-only view. Sign in with GitHub to watch the live transcript."
NO_SESSION = "Read-only view. The live transcript needs a signed-in session."
NO_STREAM = "No live transcript recorded for this run"

HARNESS = _patched(STORY_HARNESS, [
    ("const steps = [];", "const steps = [];\n" + EVENT_SOURCE),
    ("    } else if (kind === 'record') {",
     "    } else if (kind === 'thread') {\n"
     "      const thread = find(ids.storyview, n => n.attrs.id === 'run-thread');\n"
     "      const button = thread && find(thread, n => n.tagName === 'button');\n"
     "      steps.push({thread: {text: thread ? thread.textContent : null, button: button ? button.textContent : null,\n"
     "        sources: sources.length}});\n"
     "    } else if (kind === 'run') {\n"
     "      const view = find(ids.storyview, n => n.attrs.id === 'tk-view');\n"
     "      const slot = id => find(view, n => n.attrs.id === id);\n"
     "      const walk = (n, pred) => n.children.flatMap(c => (pred(c) ? [c] : []).concat(walk(c, pred)));\n"
     "      const thread = slot('run-thread'), drop = find(thread, n => n.className === 'rv-drop');\n"
     "      const rows = walk(thread, n => n.tagName === 'li').map(n => ({seq: n.attrs['data-seq'], cls: n.className,\n"
     "        text: n.children.length ? n.children.map(c => c.textContent) : n.textContent}));\n"
     "      const rail = walk(slot('run-rail'), n => n.tagName === 'summary').map(n => n.textContent);\n"
     "      const notice = find(thread, n => n.className === 'rv-notice');\n"
     "      steps.push({run: {badge: slot('run-head').textContent, rows, rail, notice: notice ? notice.textContent : null,\n"
     "        drop: drop && !drop.hidden ? drop.textContent : null,\n"
     "        sources: sources.map(s => [s.url, s.readyState])}});\n"
     "    } else if (kind === 'frame') {\n"
     "      const src = source(-1); src.readyState = 1;\n"
     "      src.emit('message', {data: JSON.stringify(arg), lastEventId: String(arg.seq)});\n"
     "    } else if (kind === 'reopen') {\n"
     "      const src = source(-1); src.readyState = 1; src.emit('open', {});\n"
     "    } else if (kind === 'end') {\n"
     "      source(-1).emit('end', {data: ''});\n"
     "    } else if (kind === 'error') {\n"
     "      const src = source(-1); src.readyState = arg; src.emit('error', {});\n"
     "    } else if (kind === 'record') {"),
])
RUN = ["run", None]
THREAD = ["thread", None]


def _session(**body) -> dict:
    return {"/api/session": {"status": 200, "body": body}}


SIGNED_IN = _session(signed_in=True, login="max", csrf="x")


def _running(snapshot: dict) -> dict:
    return next(r for r in snapshot["running"] if f"{r['repo']}#{r['ticket_id']}" == RUNNING)


def _streamed(snapshot: dict, has_stream: bool) -> dict:
    _running(snapshot)["telemetry"]["has_stream"] = has_stream
    return snapshot


def _threads(tmp_path: Path, snapshot: dict, api: dict | None, where: str = _query(RUNNING),
             actions: list | None = None) -> tuple[list[dict], dict]:
    script = render_static_assets(snapshot)["app.js"]
    out = run_harness(tmp_path, HARNESS, script, snapshot, "story", STORY_IDS, (actions or []) + [THREAD],
                      where, tickets_json(snapshot), api)
    return [step["thread"] for step in out["steps"] if "thread" in step], out


def _no_stream_request(out: dict) -> None:
    assert not [s for s in out["steps"] if "stream" in s], "no EventSource was constructed"
    assert not [u for u in out["asks"] if "/stream" in u], "no fetch reached /api/jobs/*/stream"


@needs_node
@pytest.mark.parametrize(("api", "notice", "button"), [
    (_session(signed_in=False), SIGN_IN, "Sign in with GitHub"),
    ({"/api/session": {"status": 404, "body": {}}}, NO_SESSION, None),
])
def test_a_signed_out_run_view_shows_the_read_only_notice_and_requests_no_stream(
    tmp_path: Path, api: dict, notice: str, button: str | None,
) -> None:
    snapshot = _streamed(_live_snapshot(tmp_path, LIVE_ROW), True)
    (thread,), out = _threads(tmp_path, snapshot, api, actions=[["poll", {}]] * 3)
    assert thread == {"text": notice + (button or ""), "button": button, "sources": 0}
    _no_stream_request(out)


@needs_node
def test_a_running_job_without_a_recorded_stream_says_so_and_opens_no_event_source(tmp_path: Path) -> None:
    snapshot = _streamed(_live_snapshot(tmp_path, LIVE_ROW), False)
    (thread,), out = _threads(tmp_path, snapshot, SIGNED_IN, actions=[["poll", {}]] * 3)
    assert thread == {"text": NO_STREAM, "button": None, "sources": 0}
    _no_stream_request(out)


def _finished_job(snapshot: dict, has_stream: bool) -> str:
    row = _running(_with_ids(snapshot))
    job = next(j for v in row["flow"]["visits"] for j in v.get("jobs") or [] if j.get("finished"))
    job["has_stream"] = has_stream
    return "".join(job["job_parts"])


@needs_node
@pytest.mark.parametrize(("has_stream", "text"), [(False, NO_STREAM), (True, "")])
def test_a_finished_job_shows_the_no_stream_line_unless_it_recorded_one(
    tmp_path: Path, has_stream: bool, text: str,
) -> None:
    snapshot = _live_snapshot(tmp_path, LIVE_ROW)
    job = _finished_job(snapshot, has_stream)
    (thread,), out = _threads(tmp_path, snapshot, SIGNED_IN, HASH + "&job=" + job)
    assert thread == {"text": text, "button": None, "sources": int(has_stream)}
    if not has_stream:
        _no_stream_request(out)


@needs_node
@pytest.mark.parametrize(("api", "text"), [
    (SIGNED_IN, ""),
    (_session(signed_in=True, login="max", csrf="x", replay=False), NO_STREAM),
])
def test_a_server_without_replay_shows_the_no_stream_line(tmp_path: Path, api: dict, text: str) -> None:
    snapshot = _streamed(_live_snapshot(tmp_path, LIVE_ROW), True)
    (thread,), out = _threads(tmp_path, snapshot, api)
    assert thread == {"text": text, "button": None, "sources": int(not text)}
    if text:
        _no_stream_request(out)



JOB = "".join(["a" * 16, "b" * 16])
SAY = {"seq": 1, "ts": 100.0, "kind": "assistant", "text": "Reading the drawer code."}
BURST = [
    {"seq": 2, "ts": 101.0, "kind": "tool_start", "call_id": "r", "title": "Read", "detail": "run_view.js",
     "status": "running"},
    {"seq": 3, "ts": 103.0, "kind": "tool_end", "call_id": "r", "title": "Read", "status": "ok", "output_preview": ""},
    {"seq": 4, "ts": 104.0, "kind": "tool_start", "call_id": "c", "title": "command", "detail": "pytest",
     "status": "running"},
    {"seq": 5, "ts": 113.0, "kind": "tool_end", "call_id": "c", "title": "command", "status": "error",
     "output_preview": "1 failed"},
]
AFTER_GAP = {"seq": 8, "ts": 120.0, "kind": "assistant", "text": "The test fails as expected."}
SAID = {"seq": "1", "cls": "rv-say", "text": "Reading the drawer code."}
FOLDED = {"seq": "2", "cls": "rv-burst", "text": ["2 actions", "Read 1 \u00b7 command 1", "1 error", "12s"]}
GAP = {"seq": "6", "cls": "rv-gap", "text": "earlier events rotated"}
SEEDED = ["Plan \u00b7 2 of 6 done", "Sub-agents \u00b7 1 spawned \u00b7 1 running"]


def _job_snapshot(tmp_path: Path) -> dict:
    snapshot = _streamed(_live_snapshot(tmp_path, LIVE_ROW), True)
    _running(snapshot)["job_parts"] = [JOB[:16], JOB[16:]]
    return snapshot


def _frames(*records: dict) -> list:
    return [["frame", r] for r in records]


def _runs(tmp_path: Path, actions: list) -> list[dict]:
    _, out = _threads(tmp_path, _job_snapshot(tmp_path), SIGNED_IN, actions=actions)
    return [step["run"] for step in out["steps"] if "run" in step]


STREAM = f"/api/jobs/{JOB}/stream"


@needs_node
def test_a_live_stream_shows_agent_text_gaps_and_folded_bursts_then_turns_to_replay_on_end(tmp_path: Path) -> None:
    seeded, live, ended = _runs(tmp_path, [RUN, *_frames(SAY, *BURST, AFTER_GAP), RUN, ["end", None], RUN])
    assert seeded == {"badge": "LIVE", "rows": [], "rail": SEEDED, "notice": None, "drop": None,
                      "sources": [[STREAM, 0]]}, "plan and sub-agents come from status.json before any record"
    assert live["badge"] == "LIVE" and live["sources"] == [[STREAM, 1]]
    assert live["rows"] == [SAID, FOLDED, GAP, {"seq": "8", "cls": "rv-say", "text": AFTER_GAP["text"]}]
    assert ended["badge"] == "REPLAY" and ended["rows"] == live["rows"]
    assert ended["sources"] == [[STREAM, 2]], "end closes the one stream"


@needs_node
def test_a_stream_that_answers_404_before_its_first_record_says_no_transcript_was_recorded(tmp_path: Path) -> None:
    (gone,) = _runs(tmp_path, [["error", 2], ["poll", {}], RUN])
    assert gone == {"badge": "", "rows": [], "rail": SEEDED, "notice": NO_STREAM, "drop": None,
                    "sources": [[STREAM, 2]]}


@needs_node
def test_a_dropped_stream_keeps_its_rows_and_resumes_without_repeating_them(tmp_path: Path) -> None:
    dropped, resumed = _runs(tmp_path, [*_frames(SAY, *BURST[:2]), ["error", 0], RUN,
                                        ["reopen", None], *_frames(*BURST), RUN])
    assert dropped["drop"] == "Stream dropped. Reconnecting from event 3\u2026"
    assert dropped["badge"] == "LIVE" and dropped["rows"] == [SAID, {**FOLDED, "text": ["1 action", "Read 1", "2.0s"]}]
    assert resumed["drop"] is None and resumed["rows"] == [SAID, FOLDED]
    assert resumed["sources"] == [[STREAM, 1]], "the browser reconnected the same EventSource"


@needs_node
def test_five_polls_construct_one_event_source_and_duplicate_no_row(tmp_path: Path) -> None:
    records = [SAY, *BURST, {"seq": 6, "ts": 114.0, "kind": "assistant", "text": "Fixing it."}]
    actions = _frames(*records)
    for record in [*records[3:], *records[3:5]]:
        actions += [["poll", {}], ["frame", record]]
    actions += [["frame", {"seq": 7, "ts": 115.0, "kind": "assistant", "text": "Fixed."}], RUN]
    (run,) = _runs(tmp_path, actions)
    seqs = [row["seq"] for row in run["rows"]]
    assert run["sources"] == [[STREAM, 1]], "exactly one EventSource across five polls"
    assert seqs == ["1", "2", "6", "7"] and len(seqs) == len(set(seqs)), "replayed seqs 4-6 added no row"
    assert run["rows"][1] == FOLDED


def _rerun(snapshot: dict, parts: list[str]) -> dict:
    running = copy.deepcopy(snapshot["running"])
    _running({"running": running})["job_parts"] = parts
    return {"running": running}


@needs_node
def test_a_new_job_on_the_same_ticket_keeps_one_event_source_and_its_rows_across_polls(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    nxt = "c" * 16 + "d" * 16
    actions = [RUN, ["poll", _rerun(snapshot, ["c" * 16, "d" * 16])], ["frame", SAY], *[["poll", {}]] * 5, RUN]
    _, out = _threads(tmp_path, snapshot, SIGNED_IN, HASH, actions)
    first, after = [step["run"] for step in out["steps"] if "run" in step]
    assert first["sources"] == [[STREAM, 0]]
    assert after["sources"] == [[STREAM, 2], [f"/api/jobs/{nxt}/stream", 1]], "one stream for the new job"
    assert after["badge"] == "LIVE" and after["rows"] == [SAID], "polls keep the new job's rows"


@needs_node
def test_a_stream_that_closes_after_a_drop_hides_the_reconnect_notice(tmp_path: Path) -> None:
    (closed,) = _runs(tmp_path, [["frame", SAY], ["error", 0], ["error", 2], ["poll", {}], RUN])
    assert closed["drop"] is None, "a closed stream is not reconnecting"
    assert closed["badge"] == "REPLAY" and closed["rows"] == [SAID] and closed["sources"] == [[STREAM, 2]]
