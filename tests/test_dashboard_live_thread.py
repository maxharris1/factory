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
const pushed = JSON.parse(fs.readFileSync(process.argv[3], 'utf8')).map(r => thread.push(r));
process.stdout.write(JSON.stringify({rows: thread.rows, events, pushed, highest: thread.highest}));
"""


def _feed(tmp_path: Path, records: list[dict]) -> dict:
    (tmp_path / "feed.js").write_text(FEED, encoding="utf-8")
    (tmp_path / "records.json").write_text(json.dumps(records), encoding="utf-8")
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
