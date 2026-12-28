from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from lib.dashboard import render_static_assets, tickets_json
from lib.telemetry import EventLog, LiveRun, Replay, Scrubber, Summary
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_floor import EVENT_SOURCE
from tests.test_dashboard_story import LIVE_ROW, RUNNING, STORY_HARNESS, STORY_IDS, _live_snapshot, _patched, _query
from tests.test_dashboard_ticket_view import HASH, _with_ids

SIGN_IN = "Sign in to read this run."
NO_SESSION = "Read-only view. The live transcript needs a signed-in session."
NO_STREAM = "No transcript was recorded for this run."
ENDED = "How this run endedHanded off to review: ready, CI green or ready, CI pending, start_before_ci."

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
     "      const leaves = n => n.children.length ? [n._text].concat(...n.children.map(leaves)).filter(Boolean) : [n._text];\n"
     "      const rows = walk(thread, n => n.tagName === 'li').map(n => ({seq: n.attrs['data-seq'], cls: n.className,\n"
     "        text: leaves(n)}));\n"
     "      const pill = find(view, n => n.className === 'rv-pill'), all = find(thread, n => n.className === 'rv-all');\n"
     "      const running = find(thread, n => n.className === 'rv-running');\n"
     "      const rail = walk(slot('run-rail'), n => n.tagName === 'summary').map(n => leaves(n).join(' '));\n"
     "      const agents = walk(slot('run-rail'), n => n.tagName === 'dd')[2];\n"
     "      const activity = find(slot('run-rail'), n => n.classList.contains('rr-activity') && !n.hidden);\n"
     "      const notice = find(thread, n => n.className === 'rv-notice');\n"
     "      const badge = find(slot('run-head'), n => n.classList.contains('sd-badge'));\n"
     "      steps.push({run: {badge: badge ? badge.textContent : '', rows, rail, agents: agents.textContent,\n"
     "        notice: notice ? notice.textContent : null,\n"
     "        drop: drop && !drop.hidden ? drop.textContent : null,\n"
     "        sources: sources.map(s => [s.url, s.readyState])},\n"
     "        follow: {top: thread.scrollTop, pill: pill.hidden ? null : pill.textContent, all: all ? all.textContent : null,\n"
     "        activity: activity && activity.open ? leaves(activity) : null,\n"
     "        statusLines: walk(thread, n => n.className === 'rv-running' && !n.hidden).length,\n"
     "        running: running && !running.hidden ? leaves(running) : null,\n"
     "        expanded: walk(thread, n => n.className === 'rv-fold').map(n => n.attrs['aria-expanded']),\n"
     "        running_after_rows: running ? thread.children.indexOf(running) > thread.children.indexOf(find(thread, n => n.tagName === 'ol')) : false,\n"
     "        square: running ? walk(running, n => n.className === 'rv-square').map(sq => ({hidden: sq.attrs['aria-hidden'], cells: sq.children.length})) : [],\n"
     "        steer_kids: walk(thread, n => n.className === 'rv-steer').map(n => n.children.map(c => c.className))}});\n"
     "    } else if (kind === 'frame') {\n"
     "      const src = source(-1); src.readyState = 1;\n"
     "      src.emit('message', {data: JSON.stringify(arg), lastEventId: String(arg.seq)});\n"
     "    } else if (kind === 'fold') {\n"
     "      const row = find(ids.storyview, n => n.tagName === 'li' && n.attrs['data-seq'] === String(arg));\n"
     "      fire(find(row, n => n.className === 'rv-fold'), 'click');\n"
     "    } else if (kind === 'scroll') {\n"
     "      const thread = find(ids.storyview, n => n.attrs.id === 'run-thread');\n"
     "      Object.assign(thread, arg); fire(thread, 'scroll');\n"
     "    } else if (kind === 'reopen') {\n"
     "      const src = source(-1); src.readyState = 1; src.emit('open', {});\n"
     "    } else if (kind === 'signed-out') {\n"
     "      evalsAnswer['/api/session'] = {status: 200, body: {signed_in: false}};\n"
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
    assert thread == {"text": text + ENDED, "button": None, "sources": int(has_stream)}
    if not has_stream:
        _no_stream_request(out)


@needs_node
@pytest.mark.parametrize(("api", "text", "streams"), [
    (SIGNED_IN, "Workingfollowing live", True),
    (_session(signed_in=True, login="max", csrf="x", replay=False), NO_STREAM, False),
])
def test_a_server_without_replay_shows_the_no_stream_line(tmp_path: Path, api: dict, text: str, streams: bool) -> None:
    snapshot = _streamed(_live_snapshot(tmp_path, LIVE_ROW), True)
    (thread,), out = _threads(tmp_path, snapshot, api)
    assert thread == {"text": text, "button": None, "sources": int(streams)}
    if not streams:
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
SAID = {"seq": "1", "cls": "rv-say", "text": ["Reading the drawer code."]}
GAP = {"seq": "6", "cls": "rv-gap", "text": ["earlier events rotated"]}
SEEDED = ["Plan \u00b7 2 of 6 done", "Tests \u00b7 2 runs", "This run", "run facts"]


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
def test_a_live_stream_shows_agent_text_and_gaps_then_turns_to_replay_on_end(tmp_path: Path) -> None:
    seeded, live, ended = _runs(tmp_path, [RUN, *_frames(SAY, *BURST, AFTER_GAP), RUN, ["end", None], RUN])
    assert seeded == {"badge": "LIVE", "rows": [], "rail": ["Activity No actions yet", *SEEDED],
                      "agents": "1 running", "notice": None, "drop": None,
                      "sources": [[STREAM, 0]]}, "plan and sub-agents come from status.json before any record"
    assert live["badge"] == "LIVE" and live["sources"] == [[STREAM, 1]]
    assert live["rows"] == [SAID, GAP, {"seq": "8", "cls": "rv-say", "text": [AFTER_GAP["text"]]}]
    assert ended["badge"] == "REPLAY" and ended["rows"] == live["rows"]
    assert ended["sources"] == [[STREAM, 2]], "end closes the one stream"


@needs_node
def test_a_stream_that_answers_404_before_its_first_record_says_no_transcript_was_recorded(tmp_path: Path) -> None:
    (gone,) = _runs(tmp_path, [["error", 2], ["poll", {}], RUN])
    assert gone == {"badge": "LIVE", "rows": [], "rail": SEEDED, "agents": "1 running", "notice": NO_STREAM, "drop": None,
                    "sources": [[STREAM, 2]]}


@needs_node
def test_a_dropped_stream_keeps_its_rows_and_resumes_without_repeating_them(tmp_path: Path) -> None:
    dropped, resumed = _runs(tmp_path, [*_frames(SAY, *BURST[:2]), ["error", 0], RUN,
                                        ["reopen", None], *_frames(*BURST), RUN])
    assert dropped["drop"] == "Stream dropped. Reconnecting from event 3\u2026"
    assert dropped["badge"] == "LIVE" and dropped["rows"] == [SAID]
    assert resumed["drop"] is None and resumed["rows"] == [SAID]
    assert dropped["rail"][0] == "Activity 1 action" and resumed["rail"][0] == "Activity 2 actions"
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
    assert seqs == ["1", "6", "7"] and len(seqs) == len(set(seqs)), "replayed seqs 4-6 added no row"
    assert run["rail"][0] == "Activity 2 actions"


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


T = 1800000000.0
ROWS = [
    {"seq": 1, "ts": T - 60, "kind": "assistant", "text": "Reading the drawer code."},
    {"seq": 2, "ts": T - 59, "kind": "plan", "plan": [{"text": "Read the drawer", "status": "in_progress"},
                                                     {"text": "Write the tests", "status": "pending"}]},
    {"seq": 3, "ts": T - 58, "kind": "thinking", "text": "Check the callers first.", "duration_ms": 9000},
    {"seq": 4, "ts": T - 57, "kind": "tool_start", "call_id": "r", "title": "Read", "detail": "run_view.js",
     "status": "running", "input": {"file_path": "/secret/arguments"}},
    {"seq": 5, "ts": T - 55, "kind": "tool_end", "call_id": "r", "title": "Read", "status": "ok", "output_preview": "x"},
    {"seq": 6, "ts": T - 54, "kind": "tool_start", "call_id": "c", "title": "command", "detail": "pytest",
     "status": "running"},
    {"seq": 7, "ts": T - 45, "kind": "tool_end", "call_id": "c", "title": "command", "status": "error",
     "output_preview": "1 failed"},
    {"seq": 8, "ts": T - 44, "kind": "subagent",
     "subagents": [{"kind": "Explore", "description": "find callers", "status": "running"}]},
    {"seq": 9, "ts": T - 40, "kind": "steer", "actor": "qa-approver", "op": "nudge", "text": "Run the tests again.",
     "status": "applied", "pinned_to_pr": True},
    {"seq": 10, "ts": T - 5, "kind": "plan", "plan": [{"text": "Read the drawer", "status": "done"},
                                                      {"text": "Write the tests", "status": "in_progress"}]},
    {"seq": 11, "ts": T - 3, "kind": "tool_start", "call_id": "e", "title": "Edit", "detail": "run_view.js",
     "status": "running"},
    {"seq": 12, "ts": T - 2, "kind": "subagent",
     "subagents": [{"kind": "Explore", "description": "find callers", "status": "finished"}]},
]


def _view(tmp_path: Path, actions: list) -> list[dict]:
    _, out = _threads(tmp_path, _job_snapshot(tmp_path), SIGNED_IN, actions=actions)
    return [{**step["run"], **step["follow"]} for step in out["steps"] if "run" in step]


@needs_node
def test_thread_keeps_messages_thinking_steers_and_live_status(tmp_path: Path) -> None:
    folded, thought = _view(tmp_path, [*_frames(*ROWS), RUN, ["click", {"cls": "rv-fold"}], RUN])
    assert folded["rows"] == [
        SAID,
        {"seq": "3", "cls": "rv-thinking", "text": ["thought for 9s", "show"]},
        {"seq": "9", "cls": "rv-steer", "text": ["qa-approver", "delivered", "pinned to PR", "Run the tests again."]},
    ]
    assert folded["running"] == ["Editing run_view.js · 6.0s", "following live"]
    assert folded["all"] is None
    assert thought["rows"][1]["text"] == ["thought for 9s", "hide", "Check the callers first."]
    assert "/secret/arguments" not in str(thought)


@needs_node
def test_the_thread_follows_live_until_scrolled_up_then_offers_a_jump_to_live_pill(tmp_path: Path) -> None:
    said = [{"seq": n, "ts": T, "kind": "assistant", "text": f"frame {n}"} for n in range(1, 5)]
    bottom, held, jumped, ended = _view(tmp_path, [
        ["frame", said[0]], ["scroll", {"scrollHeight": 900, "clientHeight": 300, "scrollTop": 600}],
        ["frame", said[1]], RUN, ["scroll", {"scrollTop": 0}], ["frame", said[2]], ["frame", said[3]], RUN,
        ["click", {"cls": "rv-pill"}], RUN, ["end", None], RUN])
    assert bottom["top"] == 900 and bottom["pill"] is None, "at the end, a new record keeps the thread at the end"
    assert held["top"] == 0 and held["pill"] == "2 new · jump to live", "scrolled up, the view does not move"
    assert jumped["top"] == 900 and jumped["pill"] is None
    assert ended["badge"] == "REPLAY" and ended["running"] is None


def _agents(live: LiveRun, seq: int, now: float) -> dict:
    return {"seq": seq, "ts": now, "kind": "subagent", "subagents": json.loads(live.row(lambda v, _limit: v)["subagents"])}


@needs_node
def test_activity_counts_both_sub_agents_when_two_share_a_label(tmp_path: Path) -> None:
    live, records = LiveRun(), []
    for seq, (now, item, done) in enumerate([
        (100.0, {"tool": "spawn_agent", "status": "completed", "receiver_thread_ids": ["A"]}, True),
        (105.0, {"tool": "spawn_agent", "status": "completed", "receiver_thread_ids": ["B"]}, True),
        (142.0, {"tool": "wait", "agents_states": {"A": {"status": "completed"}}}, True),
    ], start=1):
        live.codex_collab(f"call-{seq}", item, now, done=done)
        records.append(_agents(live, seq, now))
    (run,) = _view(tmp_path, [*_frames(*records), RUN])
    assert run["agents"] == "1 running · 1 finished"
    assert run["activity"][-3:-1] == ["sub-agents", "1 running · 1 finished"]
    assert run["rows"] == []


@needs_node
def test_activity_keeps_counting_a_twin_after_it_leaves_the_snapshot(tmp_path: Path) -> None:
    later = [chr(c) for c in range(ord("C"), ord("J"))]
    steps = [(100.0, {"tool": "spawn_agent", "status": "completed", "receiver_thread_ids": ["A", "B"]}),
             (142.0, {"tool": "wait", "agents_states": {"A": {"status": "completed"}}})]
    for at, name in zip(range(150, 185, 5), later):
        steps += [(float(at), {"tool": "spawn_agent", "status": "completed", "receiver_thread_ids": [name]}),
                  (at + 2.0, {"tool": "wait", "agents_states": {name: {"status": "completed"}}})]
    steps.append((200.0, {"tool": "wait", "agents_states": {"B": {"status": "completed"}}}))
    live, records = LiveRun(), []
    for seq, (now, item) in enumerate(steps, start=1):
        live.codex_collab(f"call-{seq}", item, now, done=True)
        records.append(_agents(live, seq, now))
    (run,) = _view(tmp_path, [*_frames(*records), ["end", None], RUN])
    assert run["badge"] == "REPLAY"
    assert run["activity"][-3:-1] == ["sub-agents", "9 finished"]
    assert run["rows"] == []


def _replayed(tmp_path: Path, events: list[tuple[float, dict]], harness: str = "claude") -> list[dict]:
    path = tmp_path / f"replay-{harness}" / "stream.jsonl"
    path.parent.mkdir(parents=True)
    scrub = Scrubber({})
    summary = Summary(harness, scrub, replay=Replay(EventLog(path, log=lambda _line: None, records=True), scrub))
    for now, event in events:
        summary.feed(event, now)
    return [json.loads(line) for line in path.read_text().splitlines()]


THOUGHTS = {
    "claude": ({"type": "assistant", "thinking_duration_ms": 1234, "message": {"id": "m", "content": [
        {"type": "thinking", "thinking": "Claude weighs the callers.", "signature": "SIG"}]}},),
    "codex": ({"type": "item.completed", "item": {"id": "item_1", "type": "reasoning", "text": "Codex plans the fix."}},),
    "cursor": ({"type": "thinking", "subtype": "delta", "text": "Cursor reads "},
               {"type": "thinking", "subtype": "delta", "text": "the tests."},
               {"type": "thinking", "subtype": "completed"}),
}
EMPTY_THOUGHT = {"type": "assistant", "message": {"id": "e", "content": [{"type": "thinking", "thinking": ""}]}}


@needs_node
def test_each_providers_thought_opens_and_closes(tmp_path: Path) -> None:
    records = [record for harness, events in THOUGHTS.items()
               for record in _replayed(tmp_path, [(100.0, event) for event in events], harness)]
    records += _replayed(tmp_path / "empty", [(100.0, EMPTY_THOUGHT)])
    bodies = ["Claude weighs the callers.", "Codex plans the fix.", "Cursor reads the tests.", "No thought text was recorded."]
    assert [record["text"] for record in records] == [*bodies[:3], None]
    actions = _frames(*({**record, "seq": seq} for seq, record in enumerate(records, 1)))
    folds = [action for seq in range(1, 5) for action in (["fold", seq], RUN)]
    closed, *steps = _view(tmp_path, [*actions, RUN, *folds, *folds])
    assert closed["expanded"] == ["false"] * 4
    assert [row["text"][1:] for row in closed["rows"]] == [["show"]] * 4
    for step, view in enumerate(steps):
        opened = [seq <= step if step < 4 else seq > step - 4 for seq in range(4)]
        assert view["expanded"] == [str(is_open).lower() for is_open in opened]
        assert [row["text"][1:] for row in view["rows"]] == [
            ["hide", body] if is_open else ["show"] for is_open, body in zip(opened, bodies)]


def _spawn(*calls: str) -> dict:
    return {"type": "assistant", "message": {"id": "m-" + calls[0], "content": [
        {"type": "tool_use", "id": call, "name": "Agent",
         "input": {"subagent_type": "Explore", "description": f"agent {call}", "run_in_background": True}}
        for call in calls]}}


def _launched(call: str) -> dict:
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": call, "content": "Async agent launched"}]}}


def _done(call: str) -> dict:
    return {"type": "system", "subtype": "task_notification", "tool_use_id": call, "status": "completed"}


NINE = "ABCDEFGHI"


@needs_node
@pytest.mark.parametrize("events", [
    [e for n, c in enumerate(NINE) for e in ((100.0 + n, _spawn(c)), (100.1 + n, _launched(c)))]
    + [(142.0 + n, _done(c)) for n, c in enumerate(NINE)],
    [(100.0, _spawn(*NINE))] + [(100.1, _launched(c)) for c in NINE] + [(142.0 + n, _done(c)) for n, c in enumerate(NINE)],
], ids=["one-by-one", "one-batch"])
def test_activity_counts_every_finished_sub_agent_even_after_it_leaves_the_rail_snapshot(
    tmp_path: Path, events: list,
) -> None:
    (run,) = _view(tmp_path, [*_frames(*_replayed(tmp_path, events)), ["end", None], RUN])
    assert run["badge"] == "REPLAY" and "running" not in run["agents"]
    assert run["activity"][-3:-1] == ["sub-agents", "9 finished"]
    assert run["rows"] == []


@needs_node
@pytest.mark.parametrize("side", [
    {"kind": "browser", "url": "http://localhost/"},
    {"kind": "scenario", "name": "sign in"},
])
def test_the_jump_to_live_pill_counts_only_records_that_change_the_thread(tmp_path: Path, side: dict) -> None:
    said = [{"seq": n, "ts": T, "kind": "assistant", "text": f"frame {n}"} for n in range(1, 41)]
    held, more = _view(tmp_path, [
        *_frames(*said), ["scroll", {"scrollHeight": 1000, "clientHeight": 300, "scrollTop": 0}],
        ["frame", {**side, "seq": 41, "ts": T}], RUN,
        ["frame", {"seq": 42, "ts": T, "kind": "assistant", "text": "frame 42"}], RUN])
    assert held["pill"] is None and len(held["rows"]) == 40, "a side event adds nothing to the thread"
    assert more["pill"] == "1 new · jump to live"


@needs_node
def test_status_line_says_working_without_a_running_tool_and_stays_last(tmp_path: Path) -> None:
    initial, after_frame, reading, running_cmd, running_tests, custom, after_tool, ended = _view(tmp_path, [
        RUN,
        ["frame", {"seq": 1, "ts": T, "kind": "assistant", "text": "frame 1"}], RUN,
        ["frame", {"seq": 2, "ts": T - 3, "kind": "tool_start", "call_id": "a", "title": "Read", "detail": "run_view.js", "status": "running"}], RUN,
        ["frame", {"seq": 3, "ts": T - 3, "kind": "tool_start", "call_id": "b", "title": "command", "detail": "pytest", "status": "running"}], RUN,
        ["frame", {"seq": 4, "ts": T - 3, "kind": "tool_start", "call_id": "c", "title": "command", "detail": "Running tests", "status": "running"}], RUN,
        ["frame", {"seq": 5, "ts": T - 3, "kind": "tool_start", "call_id": "d", "title": "Grep", "detail": "rv-running", "status": "running"}], RUN,
        ["frame", {"seq": 6, "ts": T, "kind": "tool_end", "call_id": "a", "title": "Read", "status": "ok"}],
        ["frame", {"seq": 7, "ts": T, "kind": "tool_end", "call_id": "b", "title": "command", "status": "ok"}],
        ["frame", {"seq": 8, "ts": T, "kind": "tool_end", "call_id": "c", "title": "command", "status": "ok"}],
        ["frame", {"seq": 9, "ts": T, "kind": "tool_end", "call_id": "d", "title": "Grep", "status": "ok"}], RUN,
        ["end", None], RUN,
    ])
    for live in (initial, after_frame, after_tool):
        assert live["running"] == ["Working", "following live"]
        assert live["running_after_rows"] is True
        assert live["square"] == [{"hidden": "true", "cells": 4}]
    assert reading["running"] == ["Reading run_view.js · 6.0s", "following live"]
    assert running_cmd["running"] == ["Running pytest · 6.0s", "following live"]
    assert running_tests["running"] == ["Running tests · 6.0s", "following live"]
    assert custom["running"] == ["Grep rv-running · 6.0s", "following live"]
    assert ended["badge"] == "REPLAY" and ended["running"] is None


@needs_node
def test_pause_resume_and_stop_render_as_one_line_markers_and_a_nudge_keeps_its_block(tmp_path: Path) -> None:
    records = [
        {"seq": 1, "ts": T, "kind": "steer", "actor": "qa-approver", "op": "pause", "status": "applied"},
        {"seq": 2, "ts": T + 1, "kind": "steer", "actor": "qa-approver", "op": "resume", "status": "delivered"},
        {"seq": 3, "ts": T + 2, "kind": "steer", "actor": "qa-approver", "op": "stop", "status": "rejected"},
        {"seq": 4, "ts": T + 3, "kind": "steer", "actor": "qa-approver", "op": "pause", "status": "queued"},
        {"seq": 5, "ts": T + 4, "kind": "steer", "actor": "qa-approver", "op": "nudge", "status": "queued", "text": "Check the cap."},
    ]
    (run,) = _view(tmp_path, [*_frames(*records), RUN])
    assert run["rows"] == [
        {"seq": "1", "cls": "rv-steer", "text": ["qa-approver paused the run"]},
        {"seq": "2", "cls": "rv-steer", "text": ["qa-approver resumed the run"]},
        {"seq": "3", "cls": "rv-steer", "text": ["qa-approver asked to stop · rejected"]},
        {"seq": "4", "cls": "rv-steer", "text": ["qa-approver asked to pause · queued"]},
        {"seq": "5", "cls": "rv-steer", "text": ["qa-approver", "queued", "Check the cap."]},
    ]
    assert run["steer_kids"] == [
        ["rv-marker rv-marker-pause"],
        ["rv-marker rv-marker-resume"],
        ["rv-marker rv-marker-stop rv-bad"],
        ["rv-marker rv-marker-pause"],
        ["rv-steer-box rv-steer-muted"],
    ]


@needs_node
def test_a_stream_closed_by_a_sign_out_elsewhere_asks_for_a_sign_in_and_does_not_end_the_run(tmp_path: Path) -> None:
    _, out = _threads(tmp_path, _job_snapshot(tmp_path), SIGNED_IN, actions=[
        ["frame", SAY], RUN, ["signed-out", None], ["error", 2], ["settle", None], RUN])
    live, closed = [step["run"] for step in out["steps"] if "run" in step]
    thread = [step["thread"] for step in out["steps"] if "thread" in step][-1]
    assert (live["badge"], closed["badge"]) == ("LIVE", "LIVE")
    assert "Sign in to read this run." in thread["text"] and "Your sign-in has ended." in thread["text"]
    assert "How this run ended" not in thread["text"]
