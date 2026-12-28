from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.harnesses.codex import DRIVER
from lib.harnesses.codex_translate import ITEM_TYPES, NOTIFICATIONS, Usage, translate
from lib.telemetry import EventLog, Replay, Scrubber, Summary, final_message

FIXTURES = Path(__file__).parent / "fixtures" / "telemetry"
FIXTURE = FIXTURES / "codex_exec.jsonl"
THREAD = "0199a213-81c0-7800-8aa1-bbab2a035a53"
HANDOFF = "Done.\n\nORCH-HANDOFF: 7443778534"
CWD = "/home/codex-bot/factory-work/acme"


def at(turn: str, item: dict) -> dict:
    return {"threadId": THREAD, "turnId": turn, "item": item}


def command(ident: str, text: str, status: str, output: str | None, code: int | None) -> dict:
    return {
        "type": "commandExecution", "id": ident, "command": text, "cwd": CWD, "processId": None,
        "status": status, "commandActions": [], "aggregatedOutput": output, "exitCode": code, "durationMs": None,
    }


def tokens(inp: int, cached: int, out: int) -> dict:
    return {"totalTokens": inp + out, "inputTokens": inp, "cachedInputTokens": cached, "outputTokens": out,
            "reasoningOutputTokens": 0}


def usage_update(turn: str, inp: int, cached: int, out: int) -> tuple[str, dict]:
    return "thread/tokenUsage/updated", {
        "threadId": THREAD, "turnId": turn,
        "tokenUsage": {"total": tokens(inp, cached, out), "last": tokens(1, 0, 1), "modelContextWindow": 272000},
    }


def turn_started(turn: str) -> tuple[str, dict]:
    return "turn/started", {"threadId": THREAD, "turn": {"id": turn, "items": [], "status": "inProgress", "error": None}}


def turn_completed(turn: str, status: str, error: dict | None = None) -> tuple[str, dict]:
    return "turn/completed", {"threadId": THREAD, "turn": {"id": turn, "items": [], "status": status, "error": error}}


def user_message(turn: str, ident: str) -> tuple[str, dict]:
    content = [{"type": "text", "text": "Build ticket 3301.", "text_elements": []}]
    return "item/completed", at(turn, {"type": "userMessage", "id": ident, "clientId": None, "content": content})


THREAD_START_REPLY = (
    "thread/start",
    {
        "model": "gpt-5.2-codex", "modelProvider": "openai", "cwd": CWD, "approvalPolicy": "never",
        "sandbox": {"type": "workspaceWrite"},
        "thread": {"id": THREAD, "path": "/tmp/rollout.jsonl", "status": {"type": "idle"}, "ephemeral": False,
                   "cwd": CWD, "turns": []},
    },
)

CURL = "bash -lc 'curl -H \"Authorization: Bearer @@API_KEY@@\" api.example.invalid'"

APP_SERVER_RUN = [
    THREAD_START_REPLY,
    turn_started("turn-1"),
    user_message("turn-1", "user-0"),
    ("item/completed", at("turn-1", {"type": "reasoning", "id": "item_0", "summary": ["**Looking at the tests**"],
                                      "content": []})),
    ("item/started", at("turn-1", command("item_1", "bash -lc ls", "inProgress", None, None))),
    ("item/updated", at("turn-1", command("item_1", "bash -lc ls", "inProgress", "README.md\n", None))),
    ("item/completed", at("turn-1", command("item_1", "bash -lc ls", "completed", "README.md\nlib\n", 0))),
    ("item/completed", at("turn-1", {
        "type": "fileChange", "id": "item_2", "status": "completed",
        "changes": [
            {"path": f"{CWD}/lib/app.py", "kind": {"type": "update", "move_path": None}, "diff": "@@ -1 +1 @@"},
            {"path": "tests/test_app.py", "kind": {"type": "add"}, "diff": "+def test(): pass"},
        ],
    })),
    ("item/started", at("turn-1", command("item_3", "bash -lc 'pytest -q'", "inProgress", None, None))),
    ("item/completed", at("turn-1", command("item_3", "bash -lc 'pytest -q'", "completed",
                                             "..\n2 passed in 0.10s\n", 0))),
    ("item/completed", at("turn-1", {
        "type": "mcpToolCall", "id": "item_4", "server": "github", "tool": "get_pr", "status": "completed",
        "arguments": {"number": 3301}, "result": None, "error": None, "durationMs": 12,
    })),
    ("item/started", at("turn-1", command("item_5", CURL, "inProgress", None, None))),
    ("item/completed", at("turn-1", command("item_5", CURL, "failed", "curl: (7) failed", 7))),
    usage_update("turn-1", 24763, 24448, 122),
    ("item/completed", at("turn-1", {"type": "agentMessage", "id": "item_6", "text": HANDOFF, "phase": None})),
    turn_completed("turn-1", "completed"),
]


def translated(messages: list[tuple[str, dict]]) -> list[dict]:
    events: list[dict] = []
    usage = Usage()
    for method, params in messages:
        out, usage = translate(method, params, usage)
        events.extend(out)
    return events


def fixture(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def exec_stream() -> list[dict]:
    events = fixture(FIXTURE)
    for event in events:
        if event.get("item", {}).get("type") == "agent_message":
            event["item"]["text"] = HANDOFF
    return events


def summarize(events: list[dict]) -> Summary:
    summary = Summary("codex", Scrubber({}))
    for index, event in enumerate(events):
        summary.feed(event, 1000.0 + index)
    return summary


def handoff(events: list[dict]) -> str | None:
    texts = [text for event in events if (text := final_message(event, "codex")) is not None]
    return texts[-1] if texts else None


def test_tables_cover_the_notifications_and_items():
    assert set(NOTIFICATIONS) == {
        "thread/start", "turn/started", "item/started", "item/updated", "item/completed",
        "thread/tokenUsage/updated", "turn/plan/updated", "turn/completed", "error",
    }
    assert {
        "agentMessage", "reasoning", "commandExecution", "fileChange", "mcpToolCall", "webSearch", "collabAgentToolCall",
    } <= set(ITEM_TYPES)
    assert "userMessage" not in ITEM_TYPES


def test_every_translated_event_is_one_the_codex_driver_handles():
    events = translated(APP_SERVER_RUN)
    assert events
    for event in events:
        assert DRIVER.handles_event(DRIVER.event_kind(event)), event


def test_app_server_run_summarizes_like_the_equivalent_exec_stream():
    exec_events = exec_stream()
    ours = translated(APP_SERVER_RUN)
    want, got = summarize(exec_events), summarize(ours)

    assert got.thread_id == want.thread_id == THREAD
    assert (got.tokens_in, got.tokens_cached, got.tokens_out) == (want.tokens_in, want.tokens_cached, want.tokens_out)
    assert (got.tokens_in, got.tokens_cached, got.tokens_out) == (24763, 24448, 122)
    assert got.tool_calls == want.tool_calls
    assert got.commands == want.commands == 3
    assert got.files_touched == want.files_touched == 2
    assert got.turns == want.turns == 1
    assert got.cli_reason == want.cli_reason == "completed"
    assert [(s["kind"], s["label"], s["status"]) for s in got.steps] == [
        (s["kind"], s["label"], s["status"]) for s in want.steps
    ]
    assert handoff(ours) == handoff(exec_events) == HANDOFF


def test_exec_event_types_line_up_with_the_exec_stream():
    ours = [(e["type"], e.get("item", {}).get("id")) for e in translated(APP_SERVER_RUN)]
    theirs = [(e["type"], e.get("item", {}).get("id")) for e in exec_stream()]
    assert [pair for pair in ours if pair != ("item.updated", "item_1")] == theirs


def test_app_server_reasoning_gives_one_record_without_raw_content(tmp_path: Path):
    def delta(kind: str, text: str) -> tuple[str, dict]:
        return f"item/reasoning/{kind}", {"threadId": THREAD, "turnId": "turn-1", "itemId": "rs_1", "delta": text,
                                          "summaryIndex": 0}

    path = tmp_path / "stream.jsonl"
    scrub = Scrubber({"API_KEY": "sk-app-server-secret-value"})
    replay = Replay(EventLog(path, log=lambda _line: None, records=True), scrub)
    summary = Summary("codex", scrub, replay=replay)
    for index, event in enumerate(translated([
        turn_started("turn-1"),
        ("item/started", at("turn-1", {"type": "reasoning", "id": "rs_1", "summary": [], "content": []})),
        delta("summaryTextDelta", "**Plan** first"),
        delta("textDelta", "RAW_COT"),
        ("item/completed", at("turn-1", {
            "type": "reasoning", "id": "rs_1", "summary": ["**Plan** first", "with sk-app-server-secret-value"],
            "content": ["RAW_COT"],
        })),
        turn_completed("turn-1", "completed"),
    ])):
        summary.feed(event, 1000.0 + index)
    (record,) = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert (record["kind"], record["text"]) == ("thinking", "**Plan** first with [redacted-env]")
    assert "RAW_COT" not in path.read_text(encoding="utf-8")


def test_user_messages_and_interrupted_turns_emit_nothing():
    assert translate(*user_message("turn-1", "user-0"))[0] == []
    assert translate(*turn_completed("turn-1", "interrupted"))[0] == []


def test_usage_reaches_the_summary_once_across_steered_and_interrupted_turns():
    run = [
        THREAD_START_REPLY,
        turn_started("turn-1"),
        usage_update("turn-1", 100, 40, 10),
        turn_completed("turn-1", "completed"),
        turn_started("turn-2"),
        user_message("turn-2", "user-1"),
        usage_update("turn-2", 150, 60, 20),
        turn_completed("turn-2", "interrupted"),
        turn_started("turn-3"),
        usage_update("turn-3", 200, 80, 30),
        ("item/completed", at("turn-3", {"type": "agentMessage", "id": "msg-3", "text": HANDOFF})),
        turn_completed("turn-3", "completed"),
    ]
    events = translated(run)
    completed = [e["usage"] for e in events if e["type"] == "turn.completed"]
    assert completed == [
        {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 10},
        {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 20},
    ]
    summary = summarize(events)
    assert (summary.tokens_in, summary.tokens_cached, summary.tokens_out) == (200, 80, 30)
    assert summary.turns == 3
    assert handoff(events) == HANDOFF


@pytest.mark.parametrize(
    "message, want, reason",
    [
        (turn_completed("turn-1", "failed", {"message": "model refused", "codexErrorInfo": None}),
         [{"type": "turn.failed", "error": {"message": "model refused"}}], "turn failed"),
        (("error", {"threadId": THREAD, "turnId": "turn-1", "willRetry": False,
                    "error": {"message": "stream disconnected", "codexErrorInfo": None}}),
         [{"type": "error", "message": "stream disconnected"}], "error"),
    ],
)
def test_failures_become_exec_failure_events(message, want, reason):
    events, _ = translate(*message)
    assert events == want
    summary = summarize(events)
    assert summary.cli_reason == reason
    assert summary.steps[-1]["kind"] == "error"


def test_unknown_methods_and_items_emit_nothing():
    assert translate("item/agentMessage/delta", {"threadId": THREAD, "delta": "Do"})[0] == []
    assert translate("item/completed", at("turn-1", {"type": "imageView", "id": "img-1", "path": "a.png"}))[0] == []


TODO_THREAD = "0199a213-81c0-7800-8aa1-bbab2a035a54"
TODO_TEXTS = ["Inspect the repo layout", "Write tests for @@API_KEY@@ rotation", "Run pytest"]


def plan(done: int) -> tuple[str, dict]:
    steps = [{"step": text, "status": "completed" if index < done else "inProgress" if index == done else "pending"}
             for index, text in enumerate(TODO_TEXTS)]
    return "turn/plan/updated", {"threadId": TODO_THREAD, "turnId": "turn-1", "explanation": None, "plan": steps}


def spawn(method: str, status: str, child: str, message: str | None) -> tuple[str, dict]:
    return method, {"threadId": "thread-a", "turnId": "turn-1", "item": {
        "type": "collabAgentToolCall", "id": "item_3", "tool": "spawnAgent", "status": status,
        "senderThreadId": "thread-a", "receiverThreadIds": ["thread-b"], "prompt": "PROMPT-SENTINEL write the tests",
        "model": None, "reasoningEffort": None, "agentsStates": {"thread-b": {"status": child, "message": message}},
    }}


TODO_APP_SERVER_RUN = [
    ("thread/start", {**THREAD_START_REPLY[1], "thread": {**THREAD_START_REPLY[1]["thread"], "id": TODO_THREAD}}),
    turn_started("turn-1"),
    plan(0),
    ("item/started", at("turn-1", command("item_2", "bash -lc ls", "inProgress", None, None))),
    ("item/completed", at("turn-1", command("item_2", "bash -lc ls", "completed", "README.md\n", 0))),
    plan(1),
    spawn("item/started", "inProgress", "running", None),
    spawn("item/completed", "completed", "completed", "RESULT-SENTINEL done"),
    plan(2),
    ("item/completed", at("turn-1", {"type": "agentMessage", "id": "item_4", "text": "ASSISTANT-SENTINEL Done."})),
    usage_update("turn-1", 1000, 900, 50),
    turn_completed("turn-1", "completed"),
]


def live(summary: Summary) -> dict:
    row = summary.row()
    return {key: row[key] for key in ("plan", "current_task", "last_finished", "subagents")}


def test_plan_and_subagent_state_track_the_equivalent_exec_stream_event_by_event():
    theirs = fixture(FIXTURES / "codex_todo_exec.jsonl")
    ours = translated(TODO_APP_SERVER_RUN)
    assert [e.get("item", {}).get("type", e["type"]) for e in ours] == [
        e.get("item", {}).get("type", e["type"]) for e in theirs
    ]
    want, got = Summary("codex", Scrubber({})), Summary("codex", Scrubber({}))
    for index, (exec_event, event) in enumerate(zip(theirs, ours, strict=True)):
        want.feed(exec_event, 1000.0 + index)
        got.feed(event, 1000.0 + index)
        assert live(got) == live(want), index
    subagents = json.loads(got.row()["subagents"])
    assert [(agent["status"], agent["finished_at"]) for agent in subagents] == [("finished", 1007.0)]
    assert json.loads(got.row()["plan"])[-1] == {"text": "Run pytest", "status": "in_progress"}
    assert (got.thread_id, got.commands, got.tokens_in, got.tool_calls) == (
        want.thread_id, want.commands, want.tokens_in, want.tool_calls)


def test_collab_calls_carry_tool_status_and_every_agent_state():
    events, _ = translate("item/completed", {"threadId": "parent", "turnId": "turn", "item": {
        "id": "call", "type": "collabAgentToolCall", "tool": "closeAgent", "status": "failed",
        "senderThreadId": "parent", "receiverThreadIds": ["a", "b"], "prompt": None,
        "agentsStates": {"a": {"status": "pendingInit", "message": None}, "b": {"status": "notFound", "message": "x"}},
    }})
    assert events == [{"type": "item.completed", "item": {
        "id": "call", "type": "collab_tool_call", "tool": "close_agent", "sender_thread_id": "parent",
        "receiver_thread_ids": ["a", "b"], "prompt": None,
        "agents_states": {"a": {"status": "pending_init", "message": None}, "b": {"status": "not_found", "message": "x"}},
        "status": "failed",
    }}]


@pytest.mark.parametrize(
    "status, native",
    [("inProgress", "in_progress"), ("completed", "completed"), ("failed", "failed"), ("declined", "failed")],
)
def test_file_change_status_matches_native_exec(status, native):
    item = {"id": "edit", "type": "fileChange", "status": status,
            "changes": [{"path": "test.txt", "kind": {"type": "add"}, "diff": "+foo"}]}
    ours, _ = translate("item/completed", {"threadId": "parent", "turnId": "turn", "item": item})
    theirs = [{"type": "item.completed", "item": {
        "id": "edit", "type": "file_change", "changes": [{"path": "test.txt", "kind": "add"}], "status": native,
    }}]
    assert ours == theirs
    assert summarize(ours).steps == summarize(theirs).steps
