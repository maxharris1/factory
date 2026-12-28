import re
from pathlib import Path

from lib.dashboard import render_static_assets, tickets_json
from tests.dashboard_test_support import needs_node, run_harness
from tests.test_dashboard_run_view import (
    BURST, HARNESS, RUN, SAID, SAY, SIGNED_IN, _frames, _job_snapshot, _running, _threads, _view,
)
from tests.test_dashboard_story import RUNNING, STORY_IDS, _patched, _query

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
    assert run["activity"] == ["Activity", "10 actions", "Read", "6", "Edit", "2", "Grep", "2", "show activity log"]


def test_only_failed_calls_count_and_the_last_failure_survives_replay(tmp_path: Path) -> None:
    records = [
        {**BURST[0], "seq": 1}, {**BURST[1], "seq": 2, "status": "error", "output_preview": "first"},
        {**BURST[2], "seq": 3}, {**BURST[3], "seq": 4},
        {"seq": 5, "ts": 114, "kind": "error", "title": "Rate limited, retrying"},
    ]
    first, live, ended = _view(tmp_path, [
        *_frames(*records[:2]), RUN, *_frames(*records[2:]), RUN, ["end", None], RUN])
    assert first["activity"] == ["Activity", "1 action", "Read", "1", "1 error", "first", "show activity log"]
    assert live["rows"] == [] and live["statusLines"] == 1
    assert live["activity"] == [
        "Activity", "2 actions", "Read", "1", "command", "1", "2 errors", "1 failed", "show activity log"]
    assert ended["activity"] == live["activity"] and ended["statusLines"] == 0


def test_activity_requires_a_recorded_stream(tmp_path: Path) -> None:
    snapshot = _job_snapshot(tmp_path)
    _running(snapshot)["telemetry"]["has_stream"] = False
    _, out = _threads(tmp_path, snapshot, SIGNED_IN, actions=[RUN])
    assert next(step["follow"] for step in out["steps"] if "run" in step)["activity"] is None
    (gone,) = _view(tmp_path / "gone", [["error", 2], ["settle", None], RUN])
    assert gone["activity"] is None


def test_telemetry_leaves_the_jump_to_live_count_alone(tmp_path: Path) -> None:
    empty, held = _view(tmp_path, [
        *_frames(SAY), RUN, ["scroll", {"scrollHeight": 900, "clientHeight": 300, "scrollTop": 0}],
        *_frames(*BURST, {"seq": 6, "kind": "plan", "plan": [{"text": "Test", "status": "in_progress"}]},
                 {"seq": 7, "kind": "subagent", "subagents": [{"kind": "Explore", "status": "running"}]},
                 {"seq": 8, "kind": "error", "title": "Retrying"}), RUN])
    assert empty["activity"] == ["Activity", "No actions yet", "show activity log"]
    assert held["rows"] == [SAID] and held["pill"] is None and held["top"] == 0


LOG_HARNESS = _patched(HARNESS, [
    ("agents: agents.textContent,", "agents: agents ? agents.textContent : null,"),
    ("        activity: activity && activity.open ? leaves(activity) : null,\n",
     "        activity: activity && activity.open ? leaves(activity) : null,\n"
     "        log: (l => l ? leaves(l) : null)(find(slot('run-rail'), n => n.className === 'ra-log')),\n"
     "        folds: walk(slot('run-rail'), n => n.className === 'ra-burst').map(n => n.open),\n"),
    ("    } else if (kind === 'frame') {\n",
     "    } else if (kind === 'fold') {\n"
     "      pick(arg).open = false;\n"
     "    } else if (kind === 'frame') {\n"),
])


def _log_view(tmp_path: Path, actions: list) -> list[dict]:
    snapshot = _job_snapshot(tmp_path)
    out = run_harness(tmp_path, LOG_HARNESS, render_static_assets(snapshot)["app.js"], snapshot, "story", STORY_IDS,
                      actions, _query(RUNNING), tickets_json(snapshot), SIGNED_IN)
    return [{**step["run"], **step["follow"]} for step in out["steps"] if "run" in step]


def _untimed(log: list[str]) -> list[str]:
    return [leaf for leaf in log if not re.fullmatch(r"\d\d:\d\d:\d\d", leaf)]


def test_show_activity_log_swaps_the_rail_cards_for_bursts_errors_and_sub_agents_and_back_restores_them(
        tmp_path: Path) -> None:
    agents = {"seq": 6, "ts": 105.0, "kind": "subagent",
              "subagents": [{"id": 1, "kind": "Explore", "description": "drawer callers", "status": "running"}]}
    deploy = {"call_id": "d", "title": "deploy", "detail": "prod"}
    before, opened, live, back = _log_view(tmp_path, [
        *_frames(SAY, *BURST[:3], {"seq": 5, "ts": 104.5, "kind": "error", "title": "Rate limited, retrying"}, agents),
        RUN, ["click", {"cls": "ra-more"}], RUN, ["fold", {"cls": "ra-burst"}],
        *_frames({**BURST[3], "seq": 7}, {**BURST[2], **deploy, "seq": 8, "ts": 116.0},
                 {**BURST[3], **deploy, "seq": 9, "ts": 117.0, "output_preview": "exit 1: deploy refused"}),
        RUN, ["click", {"cls": "ra-back"}], RUN])
    assert before["log"] is None and before["activity"][-1] == "show activity log"
    assert _untimed(opened["log"]) == [
        "back",
        "2 actions", "Read 1 · command 1", "2.0s",
        "Read", "run_view.js", "ok", "2.0s", "command", "pytest", "running",
        "Rate limited, retrying",
        "sub-agent", "Explore: drawer callers", "running",
    ]
    assert opened["folds"] == [True]
    assert not any(card.startswith(("Activity", "Plan", "Tests", "This run")) for card in opened["rail"])
    assert opened["rows"] == before["rows"] == [SAID]
    assert _untimed(live["log"]) == [
        "back",
        "2 actions", "Read 1 · command 1", "1 error", "12s",
        "Read", "run_view.js", "ok", "2.0s", "command", "pytest", "error", "9.0s", "1 failed",
        "Rate limited, retrying",
        "sub-agent", "Explore: drawer callers", "running",
        "1 action", "deploy 1", "1 error", "1.0s", "deploy", "prod", "error", "1.0s", "exit 1: deploy refused",
    ]
    assert live["folds"] == [False, True], "the folded burst repaints in place and stays folded"
    assert back["log"] is None
    assert back["rail"] == ["Activity 3 actions", *before["rail"][1:]]
