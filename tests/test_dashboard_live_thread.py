from __future__ import annotations

import json
import subprocess
from pathlib import Path

from lib.dashboard_static import STATIC_DIR
from tests.dashboard_test_support import NODE, needs_node

FEED = r"""
const fs = require('fs');
const liveThread = new Function(fs.readFileSync(process.argv[2], 'utf8') + '\nreturn liveThread;')();
const thread = liveThread();
const events = [];
thread.on((type, payload, isNew) => events.push({type, seq: payload.seq, isNew: !!isNew, status: payload.status}));
const input = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
if (input.seed) thread.seed(input.seed);
const pushed = input.records.map(r => thread.push(r));
process.stdout.write(JSON.stringify({rows: thread.rows, events, pushed, highest: thread.highest, plan: thread.plan, agents: thread.agents}));
"""


def _feed(tmp_path: Path, records: list[dict], seed: dict | None = None) -> dict:
    (tmp_path / "feed.js").write_text(FEED, encoding="utf-8")
    (tmp_path / "records.json").write_text(json.dumps({"records": records, "seed": seed}), encoding="utf-8")
    result = subprocess.run(
        [NODE, str(tmp_path / "feed.js"), str(STATIC_DIR / "js" / "live_thread.js"), str(tmp_path / "records.json")],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _start(seq: int, title: str, ts: float, call_id: str | None = None) -> dict:
    r = {"seq": seq, "kind": "tool_start", "title": title, "status": "running", "ts": ts}
    return r if call_id is None else {**r, "call_id": call_id}


def _end(seq: int, title: str, ts: float, status: str, call_id: str | None = None) -> dict:
    r = {"seq": seq, "kind": "tool_end", "title": title, "status": status, "ts": ts, "output_preview": f"{title} {status}"}
    return r if call_id is None else {**r, "call_id": call_id}


def _tools(out: dict) -> list[dict]:
    return [row for row in out["rows"] if row["type"] == "tool"]


@needs_node
def test_overlapping_tools_pair_by_call_id_with_their_own_durations(tmp_path: Path) -> None:
    out = _feed(tmp_path, [
        _start(1, "command", 0, "a"), _start(2, "command", 1, "b"),
        _end(3, "command", 3, "error", "b"), _end(4, "command", 10, "ok", "a"),
    ])
    a, b = _tools(out)
    assert (a["call_id"], a["dur"], a["status"], a["output_preview"]) == ("a", 10, "ok", "command ok")
    assert (b["call_id"], b["dur"], b["status"], b["output_preview"]) == ("b", 2, "error", "command error")


@needs_node
def test_tools_without_call_id_pair_first_in_first_out_by_title(tmp_path: Path) -> None:
    out = _feed(tmp_path, [
        _start(1, "Read", 0), _start(2, "Read", 1), _end(3, "Read", 4, "ok"), _end(4, "Read", 5, "error"),
    ])
    first, second = _tools(out)
    assert (first["dur"], first["status"]) == (4, "ok")
    assert (second["dur"], second["status"]) == (4, "error")


@needs_node
def test_an_end_with_no_start_is_dropped(tmp_path: Path) -> None:
    out = _feed(tmp_path, [_end(1, "deploy", 2, "error", "x"), _end(2, "deploy", 3, "error")])
    assert out["rows"] == [] and out["events"] == []


@needs_node
def test_a_reconnect_replay_yields_each_seq_once(tmp_path: Path) -> None:
    def record(seq: int) -> dict:
        return {"seq": seq, "kind": "assistant", "text": f"frame {seq}"}

    out = _feed(tmp_path, [record(s) for s in range(1, 11)] + [record(s) for s in range(6, 13)])
    assert [row["seq"] for row in out["rows"]] == list(range(1, 13))
    assert [e["seq"] for e in out["events"]] == list(range(1, 13))
    assert out["pushed"] == [True] * 10 + [False] * 5 + [True] * 2
    assert out["highest"] == 12


@needs_node
def test_end_marks_a_still_open_tool_interrupted(tmp_path: Path) -> None:
    out = _feed(tmp_path, [
        _start(1, "pytest", 0, "p"), _end(2, "pytest", 2.5, "ok", "p"),
        _start(3, "deploy", 3, "d"), _start(4, "Read", 4), {"kind": "end"},
    ])
    statuses = {row["title"]: row["status"] for row in _tools(out)}
    assert statuses == {"pytest": "ok", "deploy": "interrupted", "Read": "interrupted"}
    assert out["events"][-2:] == [
        {"type": "row", "seq": 3, "isNew": False, "status": "interrupted"},
        {"type": "row", "seq": 4, "isNew": False, "status": "interrupted"},
    ]


@needs_node
def test_browser_and_scenario_records_reach_listeners_and_make_no_row(tmp_path: Path) -> None:
    out = _feed(tmp_path, [
        {"seq": 1, "kind": "browser", "url": "https://example.test/"},
        {"seq": 2, "kind": "scenario", "name": "upload"},
        {"seq": 3, "kind": "plan", "plan": []},
        {"seq": 4, "kind": "subagent", "subagents": []},
        {"seq": 5, "kind": "mystery"},
    ])
    assert out["rows"] == []
    assert [(e["type"], e["seq"]) for e in out["events"]] == [("side", 1), ("side", 2), ("plan", 3), ("agents", 4)]
    assert out["pushed"] == [True, True, True, True, False]


def _say(seq: int) -> dict:
    return {"seq": seq, "kind": "assistant", "text": f"frame {seq}"}


def _plan(seq: int, ts: float, *steps: tuple[str, str]) -> dict:
    return {"seq": seq, "kind": "plan", "ts": ts, "plan": [{"text": t, "status": s} for t, s in steps]}


def _shape(out: dict) -> list[str]:
    return [row["type"] for row in out["rows"] if row["type"] != "tool"]


@needs_node
def test_twelve_tools_then_assistant_make_one_burst_with_per_kind_counts(tmp_path: Path) -> None:
    titles = ["Read"] * 5 + ["Edit"] * 4 + ["command"] * 3
    records = []
    for i, title in enumerate(titles):
        records += [_start(2 * i + 1, title, i, f"c{i}"), _end(2 * i + 2, title, i + 0.5, "ok", f"c{i}")]
    out = _feed(tmp_path, [*records, _say(25)])
    assert _shape(out) == ["burst", "say"]
    burst = out["rows"][0]
    assert (burst["count"], burst["kinds"], burst["errors"], burst["dur"]) == (12, {"Read": 5, "Edit": 4, "command": 3}, 0, 11.5)
    assert [t["seq"] for t in burst["tools"]] == [2 * i + 1 for i in range(12)]
    assert all(t["burst"] == burst["seq"] for t in _tools(out))


@needs_node
def test_a_failed_tool_counts_in_its_burst_and_stays_readable(tmp_path: Path) -> None:
    out = _feed(tmp_path, [
        _start(1, "Read", 0, "r"), _end(2, "Read", 1, "ok", "r"),
        _start(3, "command", 1, "c"), _end(4, "command", 4, "error", "c"), _say(5),
    ])
    burst = out["rows"][0]
    assert (burst["count"], burst["errors"], burst["dur"]) == (2, 1, 4)
    assert [(t["title"], t["status"]) for t in burst["failed"]] == [("command", "error")]


@needs_node
def test_steer_and_error_close_a_burst_but_thinking_does_not(tmp_path: Path) -> None:
    out = _feed(tmp_path, [
        _start(1, "Read", 0), {"seq": 2, "kind": "thinking"}, _start(3, "Read", 1),
        {"seq": 4, "kind": "steer"}, _start(5, "Edit", 2), {"seq": 6, "kind": "error"}, _start(7, "Edit", 3),
    ])
    assert _shape(out) == ["burst", "thinking", "steer", "burst", "error", "burst"]
    assert [row["count"] for row in out["rows"] if row["type"] == "burst"] == [2, 1, 1]


@needs_node
def test_a_seq_jump_inserts_a_gap_row_and_starts_a_new_burst(tmp_path: Path) -> None:
    records = [_say(s) for s in range(1, 18)]
    records += [_start(18, "Read", 0, "a"), _end(19, "Read", 1, "ok", "a"), _start(20, "Edit", 1, "b")]
    out = _feed(tmp_path, [*records, _start(40, "Read", 5, "c")])
    assert _shape(out)[-3:] == ["burst", "gap", "burst"]
    first, gap, second = [row for row in out["rows"] if row["type"] in ("burst", "gap")]
    assert (first["count"], second["count"]) == (2, 1)
    assert gap == {"type": "gap", "seq": 21, "text": "earlier events rotated"}
    assert out["highest"] == 40


@needs_node
def test_a_first_record_after_seq_1_gets_a_gap_row(tmp_path: Path) -> None:
    out = _feed(tmp_path, [_say(7), _say(8)])
    assert [(row["type"], row["seq"]) for row in out["rows"]] == [("gap", 1), ("say", 7), ("say", 8)]


@needs_node
def test_a_plan_step_change_starts_a_chapter_with_title_state_and_duration(tmp_path: Path) -> None:
    out = _feed(tmp_path, [
        _plan(1, 0, ("Read code", "in_progress"), ("Write tests", "pending")),
        _start(2, "Read", 1),
        _plan(3, 2, ("Read code", "in_progress"), ("Write tests", "pending")),
        _plan(4, 10, ("Read code", "done"), ("Write tests", "in_progress")),
        _start(5, "Edit", 11),
    ])
    assert _shape(out) == ["chapter", "burst", "chapter", "burst"]
    first, second = [row for row in out["rows"] if row["type"] == "chapter"]
    assert (first["title"], first["state"], first["start_ts"], first["dur"]) == ("Read code", "done", 0, 10)
    assert (second["title"], second["state"], second["start_ts"], second["dur"]) == ("Write tests", "in_progress", 10, None)


@needs_node
def test_seeded_plan_and_agents_are_replaced_by_the_first_stream_record(tmp_path: Path) -> None:
    seed = {"plan": [{"text": "seeded", "status": "pending"}], "subagents": [{"kind": "explore"}]}
    out = _feed(tmp_path, [_plan(1, 0, ("streamed", "in_progress"))], seed)
    assert out["plan"] == {"kind": "plan", "seq": 1, "ts": 0, "plan": [{"text": "streamed", "status": "in_progress"}]}
    assert out["agents"] == {"kind": "subagent", "subagents": [{"kind": "explore"}], "seeded": True}
    assert [(e["type"], e.get("seq")) for e in out["events"] if e["type"] in ("plan", "agents")] == [
        ("plan", None), ("agents", None), ("plan", 1),
    ]
