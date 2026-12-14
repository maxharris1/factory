from pathlib import Path

from tests.dashboard_test_support import needs_node
from tests.test_dashboard_run_view import (
    BURST, RUN, SAID, SAY, SIGNED_IN, _frames, _job_snapshot, _running, _threads, _view,
)

pytestmark = needs_node


def test_ten_tool_pairs_and_two_messages_render_two_message_rows_one_status_line_and_ten_actions(tmp_path: Path) -> None:
    records = [SAY]
    for i, title in enumerate(["Edit", "Read", "Grep", "Read", "Edit", "Grep"] + ["Read"] * 4):
        records.append({**BURST[0], "title": title, "call_id": str(i)})
        if i == 1:
            records.append({**SAY, "text": "Checking the callers."})
        records.append({**BURST[1], "title": title, "call_id": str(i)})
    frames = _frames(*({**r, "seq": n, "ts": 100 + n} for n, r in enumerate(records, 1)))
    (run,) = _view(tmp_path, [*frames, RUN])
    assert run["rows"] == [SAID, {"seq": "5", "cls": "rv-say", "text": ["Checking the callers."]}]
    assert run["statusLines"] == 1 and run["running"] == ["Working", "following live"]
    assert run["rail"][0] == "Activity 10 actions"
    assert run["activity"] == ["Activity", "10 actions", "Read", "6", "Edit", "2", "Grep", "2"]


def test_only_failed_calls_count_and_the_last_failure_survives_replay(tmp_path: Path) -> None:
    records = [
        {**BURST[0], "seq": 1}, {**BURST[1], "seq": 2, "status": "error", "output_preview": "first"},
        {**BURST[2], "seq": 3}, {**BURST[3], "seq": 4},
        {"seq": 5, "ts": 114, "kind": "error", "title": "Rate limited, retrying"},
    ]
    first, live, ended = _view(tmp_path, [
        *_frames(*records[:2]), RUN, *_frames(*records[2:]), RUN, ["end", None], RUN])
    assert first["activity"] == ["Activity", "1 action", "Read", "1", "1 error", "first"]
    assert live["rows"] == [] and live["statusLines"] == 1
    assert live["activity"] == ["Activity", "2 actions", "Read", "1", "command", "1", "2 errors", "1 failed"]
    assert ended["activity"] == live["activity"] and ended["statusLines"] == 0


def test_activity_requires_a_recorded_stream(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    _running(snapshot)["telemetry"]["has_stream"] = False
    _, out = _threads(tmp_path, snapshot, SIGNED_IN, actions=[RUN])
    assert next(step["follow"] for step in out["steps"] if "run" in step)["activity"] is None
    (gone,) = _view(tmp_path / "gone", [["error", 2], RUN])
    assert gone["activity"] is None


def test_telemetry_leaves_the_jump_to_live_count_alone(tmp_path: Path) -> None:
    empty, held = _view(tmp_path, [
        *_frames(SAY), RUN, ["scroll", {"scrollHeight": 900, "clientHeight": 300, "scrollTop": 0}],
        *_frames(*BURST, {"seq": 6, "kind": "plan", "plan": [{"text": "Test", "status": "in_progress"}]},
                 {"seq": 7, "kind": "subagent", "subagents": [{"kind": "Explore", "status": "running"}]},
                 {"seq": 8, "kind": "error", "title": "Retrying"}), RUN])
    assert empty["activity"] == ["Activity", "No actions yet"]
    assert held["rows"] == [SAID] and held["pill"] is None and held["top"] == 0
