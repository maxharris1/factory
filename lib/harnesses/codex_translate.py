from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

TOKENS = {"input_tokens": "inputTokens", "cached_input_tokens": "cachedInputTokens", "output_tokens": "outputTokens"}
ZERO = {key: 0 for key in TOKENS}


@dataclass(frozen=True)
class Usage:
    total: Mapping[str, int] = field(default_factory=lambda: dict(ZERO))
    reported: Mapping[str, int] = field(default_factory=lambda: dict(ZERO))


Events = tuple[list[dict], Usage]


def _map(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _snake(value: object) -> object:
    return re.sub(r"(?<=[a-z])(?=[A-Z])", "_", value).lower() if isinstance(value, str) else value


def _kind(value: object) -> object:
    return value.get("type") if isinstance(value, Mapping) else value


def _patch_status(value: object) -> object:
    return "failed" if value == "declined" else _snake(value)


def _mcp_result(result: object) -> dict | None:
    if not isinstance(result, Mapping):
        return None
    return {"content": result.get("content"), "structured_content": result.get("structuredContent")}


def _mcp_error(error: object) -> dict | None:
    return {"message": error.get("message")} if isinstance(error, Mapping) else None


def _agents_states(states: object) -> dict:
    return {
        thread: {"status": _snake(state.get("status")), "message": state.get("message")}
        for thread, state in _map(states).items() if isinstance(state, Mapping)
    }


ITEM_TYPES: Mapping[str, Callable[[Mapping], dict]] = {
    "agentMessage": lambda item: {"id": item.get("id"), "type": "agent_message", "text": item.get("text")},
    "reasoning": lambda item: {
        "id": item.get("id"), "type": "reasoning",
        "text": "\n".join(part for part in item.get("summary") or [] if isinstance(part, str)),
    },
    "commandExecution": lambda item: {
        "id": item.get("id"), "type": "command_execution", "command": item.get("command"),
        "aggregated_output": item.get("aggregatedOutput") or "", "exit_code": item.get("exitCode"),
        "status": _snake(item.get("status")),
    },
    "fileChange": lambda item: {
        "id": item.get("id"), "type": "file_change",
        "changes": [
            {"path": change.get("path"), "kind": _kind(change.get("kind"))}
            for change in item.get("changes") or [] if isinstance(change, Mapping)
        ],
        "status": _patch_status(item.get("status")),
    },
    "mcpToolCall": lambda item: {
        "id": item.get("id"), "type": "mcp_tool_call", "server": item.get("server"), "tool": item.get("tool"),
        "arguments": item.get("arguments"), "result": _mcp_result(item.get("result")),
        "error": _mcp_error(item.get("error")), "status": _snake(item.get("status")),
    },
    "webSearch": lambda item: {"id": item.get("id"), "type": "web_search", "query": item.get("query")},
    "collabAgentToolCall": lambda item: {
        "id": item.get("id"), "type": "collab_tool_call", "tool": _snake(item.get("tool")),
        "sender_thread_id": item.get("senderThreadId"), "receiver_thread_ids": item.get("receiverThreadIds"),
        "prompt": item.get("prompt"), "agents_states": _agents_states(item.get("agentsStates")),
        "status": _snake(item.get("status")),
    },
}


def _item(kind: str) -> Callable[[Mapping, Usage], Events]:
    def translate_item(params: Mapping, usage: Usage) -> Events:
        item = _map(params.get("item"))
        convert = ITEM_TYPES.get(str(item.get("type")))
        return ([{"type": kind, "item": convert(item)}] if convert else []), usage

    return translate_item


def _plan(params: Mapping, usage: Usage) -> Events:
    items = [
        {"text": step.get("step"), "completed": step.get("status") == "completed"}
        for step in params.get("plan") or [] if isinstance(step, Mapping)
    ]
    item = {"id": f"plan-{params.get('turnId')}", "type": "todo_list", "items": items}
    return [{"type": "item.updated", "item": item}], usage


def _token_usage(params: Mapping, usage: Usage) -> Events:
    total = _map(_map(params.get("tokenUsage")).get("total"))
    return [], Usage({key: _int(total.get(wire)) for key, wire in TOKENS.items()}, usage.reported)


def _turn_completed(params: Mapping, usage: Usage) -> Events:
    turn = _map(params.get("turn"))
    status = turn.get("status")
    if status == "completed":
        # app-server reports a running thread total; telemetry sums per-turn usage, so emit the unreported delta.
        delta = {key: _int(usage.total.get(key)) - _int(usage.reported.get(key)) for key in TOKENS}
        return [{"type": "turn.completed", "usage": delta}], Usage(usage.total, usage.total)
    if status == "failed":
        return [{"type": "turn.failed", "error": {"message": _map(turn.get("error")).get("message")}}], usage
    return [], usage


NOTIFICATIONS: Mapping[str, Callable[[Mapping, Usage], Events]] = {
    "thread/start": lambda params, usage: (
        [{"type": "thread.started", "thread_id": _map(params.get("thread")).get("id")}], usage
    ),
    "turn/started": lambda params, usage: ([{"type": "turn.started"}], usage),
    "item/started": _item("item.started"),
    "item/updated": _item("item.updated"),
    "item/completed": _item("item.completed"),
    "thread/tokenUsage/updated": _token_usage,
    "turn/plan/updated": _plan,
    "turn/completed": _turn_completed,
    "error": lambda params, usage: ([{"type": "error", "message": _map(params.get("error")).get("message")}], usage),
}


def translate(method: str, params: Mapping, usage: Usage = Usage()) -> Events:
    handler = NOTIFICATIONS.get(method)
    return handler(_map(params), usage) if handler else ([], usage)
