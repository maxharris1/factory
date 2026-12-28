"""Tail a cloud sandbox session's own transcript and upload it as telemetry batches.

A cloud brief ships this one file into the sandbox, so it imports only the standard library.
lib/cloud_telemetry.py parses what it uploads. Every command exits 0 on a telemetry failure.

    python3 -I cloud_telemetry_collector.py start|run|stop --config CONFIG
    python3 -I cloud_telemetry_collector.py hook EVENT --config CONFIG
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import heapq
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import urllib.request
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from typing import Any, BinaryIO

BATCH_VERSION = 1
BATCH_MAX_BYTES = 512 * 1024
BATCH_MAX_EVENTS = 4096
HEADER_ROOM = 1024
OUTPUT_HEAD = 8 * 1024
OUTPUT_TAIL = 16 * 1024

POLL_SECONDS = 0.1
POST_SECONDS = 3.0
MAX_BACKOFF_SECONDS = 30.0
STOP_SECONDS = 10.0
FINAL_FLUSH_SECONDS = 6.0
GIT_SECONDS = 5.0

_SECRET_NAME = re.compile(
    r"(?i)(token|secret|passw|pwd|key|auth|credential|cookie|session|webhook|private|signature)"
)
# PWD matches _SECRET_NAME, but redacting the checkout path would blank every file path the host shows.
_NOT_SECRET_NAME = re.compile(r"XDG_SESSION_\w+|DESKTOP_SESSION|(?:OLD)?PWD")
_RUN_SECRETS = frozenset({"ORCH_JOB_PROOF", "ORCH_WORKER_TAG"})
_FLAG_VALUES = frozenset({"0", "1", "true", "false", "yes", "no", "on", "off"})
_OFF = frozenset({"0", "off", "no", "false"})
_QUOTING = re.compile(r"""['"\\]""")
# A `%` that opens a URL escape. Each further round of URL quoting writes it as `%25`.
_PERCENT = "%(?:25){0,8}"
_BACKSLASHES = rf"(?:\\|{_PERCENT}5[Cc])+"
_AFTER_BACKSLASH = r"(?:(?<=\\)|(?<=5[Cc]))"
# What quoting can put between two characters of a secret, as `'\''` or `%27`. `$` opens the shell's `$'...'`.
_QUOTES_BETWEEN = (rf"""(?:['"\\]|\$(?=['"])|{_PERCENT}(?:2[27]|5[Cc])"""
                   rf"""|{_AFTER_BACKSLASH}(?:(?:u00|x)(?:2[27]|5[Cc])|042|047|134)){{0,128}}""")
_QUOTES_IN_WORD = r"""['"\\]{0,128}"""
_LETTER_ESCAPES = {"\n": "n", "\t": "t", "\r": "r", "\b": "b", "\f": "f", "\v": "v", "\a": "a", "\x1b": "[eE]"}
MIN_SECRET_LINE = 8
_TEST_COMMAND = re.compile(
    r"(?:^|[\s/;&|('\"])(?:pytest|py\.test|unittest|tox|nox|jest|vitest|mocha|rspec|phpunit"
    r"|go test|cargo test|(?:npm|yarn|pnpm|bun)(?: run)? test|make (?:test|check))\b"
)
_SUITE_SLOT = re.compile(r"(?:^|[\s/;&|('\"])suite\-slot(?=[\s;&|)'\"]|$)")
_COUNTS = re.compile(
    r"test result: (?:ok|FAILED)\. \d+ passed; \d+ failed|\b\d+ (?:passed|failed|errors?)\b"
    r"|^ORCH-SUITE-SLOT: waited \d+s, (?:running|busy)$"
)
_FORM_ASSIGNMENT = re.compile(
    r"""(?i)\b((?:x-amz-(?:signature|credential|security-token)|awsaccesskeyid|signature)(?:\\?["'])?\s*[:=]\s*"""
    r"""|policy(?:\s*=\s*|\\?["']\s*:\s*))"""
    r"""(?:\\"[^"\n]*"?|"(?:[^"\\\n]|\\.)*"?|'(?:[^'\\\n]|\\.)*'?|(?:\[redacted(?:-env)?\]|[^\s'"&,;}\])])+)"""
)

_USAGE_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
_INPUT_KEYS = ("command", "file_path", "notebook_path", "skill", "taskId", "status", "run_in_background",
               "subagent_type")
_PROSE_INPUT_KEYS = ("description", "subject", "activeForm")
_TODO_KEYS = ("content", "activeForm", "status")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,127}")
_CLAUDE_META_MAX = 64 * 1024
_CLAUDE_TASK_CAP = 256
_CLAUDE_CALL_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_TASK_NOTIFICATION = re.compile(
    r"<task-notification>\s*<task-id>(?P<task_id>[\w-]{1,128})</task-id>\s*"
    r"(?:<tool-use-id>(?P<tool_use_id>[\w-]{1,128})</tool-use-id>\s*)?"
    r"(?:<output-file>[^<]*</output-file>\s*)?<status>(?P<status>[a-z_]{1,32})</status>", re.ASCII
)

HOOK_SPOOL = "cursor-hooks.jsonl"
HOOK_STDIN_MAX = 4 * 1024 * 1024
HOOK_LINE_MAX = 64 * 1024
HOOK_LOCK_SECONDS = 1.0
HOOK_LOCK_POLL_SECONDS = 0.01
_HOOK_EVENTS = frozenset({"preToolUse", "postToolUse", "postToolUseFailure", "afterShellExecution",
                          "afterAgentThought", "afterAgentResponse", "subagentStart", "subagentStop"})
_HOOK_ID_KEYS = ("tool_use_id", "generation_id", "conversation_id", "subagent_id", "tool_call_id",
                 "parent_conversation_id", "tool_name", "subagent_type", "model")
_HOOK_ID_MAX = 256
_HOOK_PATH_KEYS = ("transcript_path", "agent_transcript_path")
_HOOK_ENUMS = {"failure_type": ("error", "timeout", "permission_denied"), "status": ("completed", "error", "aborted")}
_HOOK_NUMBER_KEYS = ("duration", "duration_ms", "message_count", "tool_call_count", "is_interrupt", "exit_code")
_HOOK_INPUT_KEYS = ("path", "filePath", "merge")
_HOOK_OUTPUT_KEYS = ("tool_output", "output", "error_message")
_HOOK_PROSE_KEYS = ("text", "summary")
_HOOK_END_KEYS = ("exit_code", "status", "failure_type")
_HOOK_FILES_MAX = 100

CURSOR_STATE_CAP = 256
CURSOR_CHILD_CAP = 32
_CURSOR_USAGE_KEYS = ("inputTokens", "cacheWriteTokens", "cacheReadTokens", "cacheCreationInputTokens",
                      "cacheReadInputTokens", "outputTokens")
_SHELL_CALL, _EDIT_CALL, _TASK_CALL, _MCP_CALL = "shellToolCall", "editToolCall", "taskToolCall", "mcpToolCall"
_CURSOR_CALLS = {name: key for key, names in {
    _SHELL_CALL: "shell bash terminal runterminalcmd",
    "readToolCall": "read readfile",
    "writeToolCall": "write writefile",
    _EDIT_CALL: "edit editfile strreplace multiedit notebookedit editnotebook",
    "patchToolCall": "patch applypatch",
    "deleteToolCall": "delete deletefile",
    "grepToolCall": "grep ripgrep",
    "globToolCall": "glob filesearch",
    "lsToolCall": "ls listdir",
    "updateTodosToolCall": "todowrite updatetodos",
    "createPlanToolCall": "createplan",
    _TASK_CALL: "task agent",
    _MCP_CALL: "callmcptool",
}.items() for name in names.split()}
_CURSOR_ARG_KEYS = ("command", "merge", "skill", "status", "taskId", "run_in_background", "subagent_type")
_CURSOR_PATH_KEYS = ("path", "file_path", "filePath", "notebook_path")


@dataclass(frozen=True)
class Config:
    url: str = field(repr=False)
    fields: dict[str, str] = field(repr=False)
    prefix: str
    job_id: str
    attempt: int
    harness: str
    cwd: str
    state_dir: str
    claude_config_dir: str | None = None
    cursor_dir: str | None = None
    interval_s: float = 1.0
    max_bytes: int = BATCH_MAX_BYTES
    missing_after_s: float = 60.0
    counters_only: bool = False


@dataclass
class CollectorState:
    next_seq: int = 1
    next_batch: int = 1
    active_path: str | None = None
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    dropped: int = 0
    missing_reported: bool = False
    final_queued: bool = False
    counted_calls: list[str] = field(default_factory=list)
    outbox: dict[str, str] | None = None
    cursor: dict[str, Any] = field(default_factory=dict)
    hooks_seen: bool = False
    transcript_hint: str | None = None
    main_conversation: str | None = None
    model: str | None = None
    turns: int = 0
    turn_index: int = 0
    background: list[str] = field(default_factory=list)
    ended: list[list[str]] = field(default_factory=list)


def _escaped_char(char: str) -> str:
    """A pattern for `char` as written, or as JSON, a shell, Python or a URL escapes it."""
    utf8, utf16 = char.encode("utf-8", "replace"), char.encode("utf-16-be", "surrogatepass").hex()
    escapes = [
        _BACKSLASHES.join(f"u(?i:{utf16[at:at + 4]})" for at in range(0, len(utf16), 4)),
        _BACKSLASHES.join(f"x(?i:{byte:02x})" for byte in utf8),
        _BACKSLASHES.join(f"{byte:03o}" for byte in utf8),
    ]
    if len(utf8) > 1 and ord(char) < 256:
        escapes.append(f"x(?i:{ord(char):02x})")
    if char in _LETTER_ESCAPES:
        escapes.append(_LETTER_ESCAPES[char])
    percent = "".join(f"{_PERCENT}(?i:{byte:02x})" for byte in utf8)
    if char == " ":
        percent += rf"|\+|{_PERCENT}2[Bb]"
    return rf"(?:{re.escape(char)}|{percent}|{_AFTER_BACKSLASH}(?:{'|'.join(escapes)}))"


def _quoted_secret(value: str) -> str:
    """A pattern for `value` however it is quoted. ASCII letters and digits are matched only as written."""
    words = re.split(r"([^A-Za-z0-9])", value)
    parts = [_QUOTES_IN_WORD.join(word) if at % 2 == 0 else "" if _QUOTING.match(word) else _escaped_char(word)
             for at, word in enumerate(words)]
    return _QUOTES_BETWEEN.join(filter(None, parts))


class Redactor:
    def __init__(self, url: str, fields: Mapping[str, str], environ: Mapping[str, str]) -> None:
        found = {url.rstrip("/")}
        for name, value in fields.items():
            name = name.lower()
            if name == "policy" or name != "key" and _SECRET_NAME.search(name):
                found.add(value)
            if name == "x-amz-credential":
                found.add(value.partition("/")[0])
        for name, value in environ.items():
            if name in _RUN_SECRETS or _SECRET_NAME.search(name) and not _NOT_SECRET_NAME.fullmatch(name):
                found.add(value)
        whole = {value.strip() for value in found
                 if value.strip().lower() not in _FLAG_VALUES and _QUOTING.sub("", value).strip()}
        lines = {line.strip() for value in whole for line in value.splitlines()}
        plain = whole | {line for line in lines if len(line) >= MIN_SECRET_LINE and _QUOTING.sub("", line)}
        longest_first = sorted(plain, key=lambda value: len(_QUOTING.sub("", value)), reverse=True)
        self._values = re.compile("|".join(map(_quoted_secret, longest_first)))

    def __call__(self, text: str) -> str:
        return _FORM_ASSIGNMENT.sub(r"\1[redacted]", self._values.sub("[redacted]", text))


def _clip(text: str) -> str:
    if len(text) <= OUTPUT_HEAD + OUTPUT_TAIL:
        return text
    return f"{text[:OUTPUT_HEAD]}\n...[truncated]...\n{text[-OUTPUT_TAIL:]}"


def _output_text(content: object) -> str:
    if isinstance(content, list):
        return "\n".join(block["text"] for block in content if isinstance(block, dict)
                         and block.get("type") == "text" and isinstance(block.get("text"), str))
    return content if isinstance(content, str) else ""


def _counts_only(output: str) -> str:
    """The test counts and suite-slot waits the host reads from `output`, and none of its other text."""
    return "\n".join(" ".join(found) for line in output.splitlines() if (found := _COUNTS.findall(line)))


def _runs_tests(command: object) -> bool:
    return isinstance(command, str) and bool(_TEST_COMMAND.search(command) or _SUITE_SLOT.search(command))


def _tool_input(
    data: object, redact: Callable[[str], str], counters_only: bool, extra: tuple[str, ...] = (),
) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    clean: dict[str, Any] = {}
    for name in _INPUT_KEYS + extra + (() if counters_only else _PROSE_INPUT_KEYS):
        value = data.get(name)
        if isinstance(value, str):
            clean[name] = redact(value)
        elif isinstance(value, (bool, int)):
            clean[name] = value
    if isinstance(data.get("todos"), list) and not counters_only:
        clean["todos"] = [
            {name: redact(todo[name]) for name in _TODO_KEYS if isinstance(todo.get(name), str)}
            for todo in data["todos"] if isinstance(todo, dict)
        ]
    return clean


def normalize_claude_record(
    record: object, redact: Callable[[str], str], *, counters_only: bool = False, counted_calls: Collection[str] = (),
) -> dict[str, Any] | None:
    """The stream-json event of a transcript record, or None for one that is never uploaded.

    With `counters_only`, a tool result keeps only its counts, and only for a call in `counted_calls`."""
    if not isinstance(record, dict) or not isinstance(message := record.get("message"), dict):
        return None

    def prose(value: object) -> str:
        return redact(value) if isinstance(value, str) and not counters_only else ""

    kind, content = record.get("type"), message.get("content")
    blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
    kept: list[dict[str, Any]] = []
    if kind == "user":
        for block in blocks:
            if block.get("type") == "tool_result":
                ident, output = redact(str(block.get("tool_use_id"))), redact(_output_text(block.get("content")))
                if counters_only:
                    output = _counts_only(output) if ident in counted_calls else ""
                kept.append({
                    "type": "tool_result", "tool_use_id": ident, "is_error": bool(block.get("is_error")),
                    "content": _clip(output),
                })
        return {"type": "user", "message": {"role": "user", "content": kept}} if kept else None
    if kind != "assistant":
        return None
    for block in blocks:
        shape = block.get("type")
        if shape == "text":
            kept.append({"type": "text", "text": prose(block.get("text"))})
        elif shape == "thinking":
            kept.append({"type": "thinking", "thinking": prose(block.get("thinking"))})
        elif shape == "redacted_thinking":
            kept.append({"type": "redacted_thinking"})
        elif shape == "tool_use":
            kept.append({
                "type": "tool_use", "id": redact(str(block.get("id") or "")),
                "name": redact(str(block.get("name") or "")),
                "input": _tool_input(block.get("input"), redact, counters_only),
            })
    event: dict[str, Any] = {"role": "assistant", "content": kept}
    if isinstance(message.get("id"), str):
        event["id"] = redact(message["id"])
    if isinstance(message.get("usage"), dict):
        usage = {name: message["usage"].get(name) for name in _USAGE_KEYS}
        event["usage"] = {name: value for name, value in usage.items() if type(value) is int}
    result = {"type": "assistant", "message": event}
    duration = record.get("thinkingDurationMs")
    if type(duration) is int and duration >= 0:
        result["thinking_duration_ms"] = duration
    return result


def claude_task_notification(record: object, redact: Callable[[str], str]) -> dict[str, Any] | None:
    attachment = record.get("attachment") if isinstance(record, dict) and record.get("type") == "attachment" else None
    if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
        return None
    prompt = attachment.get("prompt")
    found = _TASK_NOTIFICATION.match(prompt) if isinstance(prompt, str) else None
    if found is None:
        return None
    return {"type": "system", "subtype": "task_notification"} | {
        name: redact(value) for name, value in found.groupdict().items() if value is not None}


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _text_id(text: str) -> str:
    """What pairs two reports of a text that counters mode keeps out of the spool, or "" for a blank one."""
    return hashlib.sha256(text.strip().encode("utf-8", "replace")).hexdigest() if text.strip() else ""


def _hook_counts(output: str) -> str:
    """`_counts_only` of a hook output, which Cursor may send as a JSON object of streams."""
    streams = _json_object(output)
    if streams is not None:
        output = "\n".join(text for text in streams.values() if isinstance(text, str))
    return _counts_only(output)


def clean_hook_payload(
    event: str, payload: object, redact: Callable[[str], str], counters_only: bool,
) -> dict[str, Any]:
    """The allowlisted fields of a payload. Text is redacted before it is clipped, as a cut secret no longer matches."""
    if not isinstance(payload, dict):
        return {"event": event, "dropped": True}

    def clean(text: str) -> str:
        return _clip(redact(text))

    tool_input = payload.get("tool_input")
    counted = _runs_tests((tool_input if isinstance(tool_input, dict) else payload).get("command"))
    record: dict[str, Any] = {"event": event}
    for name, value in payload.items():
        if name == "tool_input":
            record[name] = _tool_input(value, clean, counters_only, _HOOK_INPUT_KEYS)
        elif name == "modified_files" and isinstance(value, list):
            record[name] = [clean(path) for path in value[:_HOOK_FILES_MAX] if isinstance(path, str)]
        elif name in _HOOK_ENUMS and value in _HOOK_ENUMS[name]:
            record[name] = value
        elif name in _HOOK_NUMBER_KEYS and isinstance(value, (int, float)) and abs(value) < 2**63:
            record[name] = value
        elif not isinstance(value, str):
            continue
        elif name in _HOOK_ID_KEYS and len(value) <= _HOOK_ID_MAX:
            record[name] = redact(value)
        elif name == "command" or name in _HOOK_PATH_KEYS:
            record[name] = clean(value)
        elif name in _HOOK_OUTPUT_KEYS and counters_only:
            record[name] = _clip(_hook_counts(redact(value))) if counted else ""
        elif name in _HOOK_PROSE_KEYS and counters_only:
            record[name] = ""
        elif name in _HOOK_OUTPUT_KEYS + _HOOK_PROSE_KEYS:
            record[name] = clean(value)
        if name == "tool_output":
            # Read before the output is clipped, or cut to its counts.
            result = _json_object(value) or {}
            exit_code = result.get("exitCode", result.get("exit_code"))
            if type(exit_code) is int and abs(exit_code) < 2**32:
                record.setdefault("exit_code", exit_code)
        elif name == "text" and counters_only:
            record["text_id"] = _text_id(clean(value))
    return record


def _call_identity(operation: object, operands: object) -> bytes:
    return hashlib.sha256(json.dumps([operation, operands], sort_keys=True).encode()).digest()


def _cursor_call(name: str, data: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    words = re.findall(r"[A-Za-z0-9]+", name.removesuffix("ToolCall"))
    key = _CURSOR_CALLS.get("".join(words).lower())
    if key == _MCP_CALL or name.lower().startswith("mcp"):
        return _MCP_CALL, {"toolName": data.get("toolName") or name.removeprefix("MCP:")}
    if key is None:
        camel = "".join(word[0].upper() + word[1:] for word in words) or "unknown"
        key = f"{camel[0].lower()}{camel[1:]}ToolCall"
    args = {name: data[name] for name in _CURSOR_ARG_KEYS if name in data}
    path = next((data[name] for name in _CURSOR_PATH_KEYS if data.get(name)), None)
    if path is not None:
        args["path"] = path
    if key == _TASK_CALL and "description" in data:
        args["description"] = data["description"]
    if "todos" in data:
        # The allowlist drops a todo's id, and the host merges todos by id.
        args["todos"] = [
            {name: todo[name] for name in ("content", "status") if name in todo}
            | {"id": hashlib.sha256(todo.get("content", "").encode("utf-8", "replace")).hexdigest()[:16]}
            for todo in data["todos"]
        ]
    return key, args


def _cursor_identity(key: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """What pairs two reports of a call: Cursor's hooks name every edit `Write`, and subagentStart has only a type."""
    if key == _TASK_CALL:
        return key, {"subagent_type": args.get("subagent_type")}
    return _EDIT_CALL if key == "writeToolCall" else key, args


def _reported_usage(usage: object) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {}
    return {name: usage[name] for name in _USAGE_KEYS + _CURSOR_USAGE_KEYS
            if type(usage.get(name)) is int and usage[name] >= 0}


def _shell_output(raw: str, terminal: str) -> str:
    """A call's own streams, or else what the terminal showed for it."""
    streams = _json_object(raw)
    if streams is not None:
        printed = next((text for name in ("stdout", "content", "output") if (text := _string(streams, name))), "")
        return "\n".join(filter(None, (printed, _string(streams, "stderr")))) or terminal
    if raw.startswith("{"):  # an object that was clipped, with its line breaks still escaped
        return terminal or raw.replace("\\n", "\n")
    return raw or terminal


def _reports_streams(raw: str) -> bool:
    streams = _json_object(raw) or {}
    return any(isinstance(streams.get(name), str) for name in ("stdout", "content", "output", "stderr"))


def _string(record: Mapping[str, Any], name: str) -> str:
    value = record.get(name)
    return value if isinstance(value, str) else ""


def _mismatch(done: dict[str, Any], report: dict[str, Any]) -> tuple[bool, bool, bool, bool]:
    """How badly a report without an id fits a call that has ended. A lower value fits better."""
    codes = done["exit_code"], report.get("exit_code")
    differ = codes[0] != codes[1]
    return (report["failed"] != done["failed"], differ and None not in codes,
            _text_id(report["text"]) != done["text_id"], differ)


def _left_over(
    held: list[dict[str, Any]], owed: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The held reports that the ended calls leave for the others, and every report that can be one of those."""
    left, matched = list(held), []
    for done in sorted(owed, key=lambda done: min(_mismatch(done, report) for report in held)):
        best = min(left, key=lambda report: _mismatch(done, report))
        left.remove(best)
        matched.append((done, best))
    possible = list(left)
    for report in possible:  # grows: an ended call that fits this one as well can have left its own instead
        possible += [best for done, best in matched
                     if best not in possible and _mismatch(done, report) == _mismatch(done, best)]
    return left, possible


def _agreed(reports: list[dict[str, Any]]) -> dict[str, Any]:
    """The text and the exit code, each only if all of `reports` have the same."""
    return {name: reports[0][name] for name in ("text", "exit_code")
            if reports and all(name in report and report[name] == reports[0][name] for report in reports)}


def _drop_oldest(kept: dict[str, Any]) -> None:
    while len(kept) > CURSOR_STATE_CAP:
        del kept[next(iter(kept))]


class CursorNormalizer:
    """Turns spooled Cursor hooks and transcript records into the stream-json events `cursor-agent` prints locally.

    Both sources can report one call or message. The first report is emitted and the other is paired with it.
    Cursor documents no call id for `subagentStop` and `afterShellExecution`. Such a report is held until only one
    call of its group (a subagent type or a shell command) can have made it.
    Each subagent has a session of its own: only reports of the same session are paired, and its events name it.
    `state` is plain JSON, changed in place: feeding a record twice counts it twice."""

    def __init__(self, state: dict[str, Any], redact: Callable[[str], str], *, counters_only: bool = False) -> None:
        self._main = state
        self._counters_only = counters_only
        self._clean: Callable[[str], str] = lambda text: _clip(redact(text))
        self._enter(None)

    def _enter(self, child: str | None) -> None:
        """Switches to the state of a subagent's session, or of the main one."""
        self._child, state = child, self._main
        if child is not None:
            children = self._main.setdefault("children", {})
            state = children[child] = children.pop(child, {})  # The one used last is the last to be dropped.
            while len(children) > CURSOR_CHILD_CAP:
                del children[next(iter(children))]
        self._state = state
        self._unpaired: list[list[str]] = state.setdefault("unpaired", [])
        self._open: dict[str, dict[str, Any]] = state.setdefault("open", {})
        self._aliases: dict[str, str] = state.setdefault("aliases", {})
        self._closed: list[str] = state.setdefault("closed", [])
        self._held: list[dict[str, Any]] = state.setdefault("held", [])
        # Calls that their postToolUse ended before the report without an id came.
        self._owed: list[dict[str, Any]] = state.setdefault("owed", [])

    def _tagged(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return events if self._child is None else [event | {"parent_tool_use_id": self._child} for event in events]

    def _session_of(self, record: dict[str, Any], child: str | None) -> str | None:
        """The session of the call that a hook names by an id, or else `child`."""
        if record.get("event") == "preToolUse":
            return child
        idents = {_string(record, "tool_use_id"), _string(record, "tool_call_id")} - {""}
        subagent_id = _string(record, "subagent_id")
        children = self._main.get("children", {})
        for session in dict.fromkeys((child, None, *children)):
            state = self._main if session is None else children.get(session, {})
            calls = [*state.get("open", {}).values(), *state.get("owed", [])]
            if (any(ident in state.get(kept, ()) for ident in idents for kept in ("open", "aliases", "closed"))
                    or subagent_id and any(call.get("subagent_id") == subagent_id for call in calls)):
                return session
        return child

    def normalize_hook(self, record: object, *, parent_tool_use_id: str | None = None) -> list[dict[str, Any]]:
        if not isinstance(record, dict) or record.get("dropped"):
            return []
        self._enter(self._session_of(record, parent_tool_use_id))
        return self._tagged(self._hook_events(record))

    def _hook_events(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        event = record.get("event")
        if event == "preToolUse":
            return self._hook_started(record)
        if event in ("postToolUse", "postToolUseFailure"):
            return self._hook_finished(record, failed=event == "postToolUseFailure")
        if event == "afterShellExecution":
            return self._shell_ran(record)
        if event == "afterAgentThought":
            return self._thought("hook", *self._prose(_string(record, "text"), _string(record, "text_id")))
        if event == "afterAgentResponse":
            return self._responded(*self._prose(_string(record, "text"), _string(record, "text_id")))
        if event == "subagentStart":
            return self._subagent_started(record)
        if event == "subagentStop":
            return self._subagent_stopped(record)
        return []

    def normalize_transcript(
        self, record: object, *, file_stem: str, offset: int, parent_tool_use_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if not isinstance(record, dict):
            return []
        message = record.get("message", record)
        if not isinstance(message, dict):
            return []
        roles = (record.get("type"), record.get("role"), message.get("role"))
        if "assistant" not in roles or "user" in roles:
            return []
        self._enter(parent_tool_use_id)
        content = message.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        blocks = blocks if isinstance(blocks, list) else []
        ident = f"transcript-{file_stem}-{offset}"
        texts: list[str] = []
        thoughts: list[dict[str, Any]] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                texts.append(block["text"])
            elif block.get("type") == "thinking" and isinstance(block.get("thinking"), str):
                thoughts += self._thought("transcript", *self._prose(self._clean(block["thinking"])))
        usage = _reported_usage(message.get("usage")) or _reported_usage(record.get("usage"))
        used = [(f"{ident}-{at}", *_cursor_call(
            self._clean(_string(block, "name")),
            _tool_input(block.get("input"), self._clean, self._counters_only, _HOOK_INPUT_KEYS + ("toolName",)),
        )) for at, block in enumerate(blocks) if isinstance(block, dict) and block.get("type") == "tool_use"]
        named = self._clean(_string(message, "id"))
        counted = self._state.pop("uncounted", [])
        text, text_id = self._prose(self._clean("".join(texts)))
        said = self._said(file_stem, text, text_id, named or ident, usage,
                          launches=any(key == _TASK_CALL for _, key, _ in used))
        started = [event for call in used for event in self._started("transcript", *call)]
        if said and not said[0]["message"]["content"] and not usage:
            if any(event["type"] == "assistant" for event in started):
                said = []  # The Task it launches already gives the message its turn.
            elif not named and not text_id:
                # Only the next record shows that this one was a whole message.
                self._state["uncounted"], said = said, []
        return self._tagged([*counted, *thoughts, *said, *started])

    def _hook_message(self, number: int) -> str:
        return f"hook-{number}" if self._child is None else f"hook-{self._child}-{number}"

    def _prose(self, text: str, text_id: str = "") -> tuple[str, str]:
        """What is emitted of a cleaned text, and the id it pairs by."""
        return "" if self._counters_only else text, text_id or _text_id(text)

    def _pair(self, source: str, operation: str, operands: object, ident: str) -> str | None:
        """The id the other source reported this under, or None once `ident` waits for the other source."""
        identity = _call_identity(operation, operands).hex()
        for at, (known, reporter, other) in enumerate(self._unpaired):
            if known == identity and reporter != source:
                del self._unpaired[at]
                return other
        self._unpaired.append([identity, source, ident])
        del self._unpaired[:-CURSOR_STATE_CAP]
        return None

    def _thought(self, source: str, text: str, text_id: str) -> list[dict[str, Any]]:
        if not text_id or self._pair(source, "thinking", text_id, "") is not None:
            return []
        return [{"type": "thinking", "subtype": "completed", "text": text}]

    def _responded(self, text: str, text_id: str) -> list[dict[str, Any]]:
        # A generation_id spans every message of a prompt, and the host keeps one turn and one usage per message id.
        if not text_id:
            return []
        _, _, textless = self._state.get("textless", ("", "", ""))
        ident = self._state.get("placeholder") or textless or self._hook_message(self._state.get("responses", 0) + 1)
        other = self._pair("hook", "text", text_id, ident)
        self._state["message_id"] = other or ident
        if other is not None:
            return []
        self._state.pop("placeholder", None)
        self._state.pop("textless", None)
        self._state["responses"] = self._state.get("responses", 0) + 1
        if ident != textless:
            self._state["untaken"] = [*self._state.get("untaken", []), ident][-CURSOR_STATE_CAP:]
        return self._message(ident, [text], {})

    def _said(
        self, file_stem: str, text: str, text_id: str, own: str, usage: dict[str, int], *, launches: bool,
    ) -> list[dict[str, Any]]:
        """Gives a transcript message one turn, however many records it spans.

        Until its text comes, the message shares a turn with a hook's text that can be its own. If that text turns
        out to be a later message's, the later one gets a turn then: a turn can be added but not taken back."""
        messages: dict[str, str] = self._state.get("messages", {})
        untaken: list[str] = self._state.get("untaken", [])
        known = messages.get(own)
        file, textless, _ = self._state.get("textless", ("", "", ""))
        if file == file_stem and (text_id or own != textless):
            self._state.pop("textless", None)
        if not (text_id or usage or launches):
            return []
        ident = known or self._state.get("placeholder", own)
        other = self._pair("transcript", "text", text_id, ident) if text_id else None
        if other in untaken:
            untaken.remove(other)
            if known is None:
                ident = other
            else:
                self._state["placeholder"] = other  # The next new message takes over the turn this one leaves.
        elif not text_id and known is None:
            if untaken and ident == own:
                ident = untaken.pop(0)
            else:
                self._state["textless"] = [file_stem, own, ident]
        if ident == self._state.get("placeholder"):
            del self._state["placeholder"]
        self._state["messages"] = messages | {own: ident}
        _drop_oldest(self._state["messages"])
        self._state["message_id"] = ident
        unreported = [text] if text_id and other is None else []
        if not unreported and not usage and (known is not None or ident != own):
            return []
        return self._message(ident, unreported, usage)

    def _message(self, ident: str, texts: list[str], usage: dict[str, int]) -> list[dict[str, Any]]:
        message = {"role": "assistant", "id": ident, "content": [{"type": "text", "text": text} for text in texts]}
        return [{"type": "assistant", "message": message | ({"usage": usage} if usage else {})}]

    def _started(
        self, source: str, ident: str, key: str, args: dict[str, Any], *, finished: bool = False,
    ) -> list[dict[str, Any]]:
        other = self._pair(source, *_cursor_identity(key, args), ident)
        if other is None:
            grouped_by = args.get({_SHELL_CALL: "command", _TASK_CALL: "subagent_type"}.get(key, ""))
            self._open[ident] = {"key": key, "args": args} | (
                {"group": self._group(key, grouped_by)} if grouped_by else {})
            _drop_oldest(self._open)
        elif source == "hook":
            self._aliases[ident] = other
            _drop_oldest(self._aliases)
        call = self._open.get(other or ident)
        if source == "hook" and call is not None:
            background = True in (args.get("run_in_background"), call["args"].get("run_in_background"))
            self._hooked(call, key != _TASK_CALL or not background, finished=finished)
        if other is not None:
            return []
        if key != _TASK_CALL:
            return [{"type": "tool_call", "subtype": "started", "call_id": ident, "tool_call": {key: {"args": args}}}]
        # The host tracks subagents only from Claude's shape. Under the last message's id it adds no turn, and as a
        # foreground call its tool_result ends the subagent.
        block = {"type": "tool_use", "id": ident, "name": "Task", "input": args | {"run_in_background": False}}
        if "message_id" not in self._state:
            # The first message to be reported takes this id over, so the two count as one turn.
            first = self._hook_message(1)
            self._state |= {"message_id": first, "placeholder": first, "responses": 1}
        return [{"type": "assistant", "message": {
            "role": "assistant", "id": self._state["message_id"], "content": [block]}}]

    def _hooked(self, call: dict[str, Any], posts: bool, *, finished: bool = False) -> None:
        """Marks a call that a hook has named, and whether a postToolUse will end it."""
        if not finished:
            # The call only starts now, so what was reported before belongs to an earlier one.
            call.pop("reports", None)
            _, owed, waiting = self._claims(call.get("group", ""))
            if not owed and not any("posts" in self._open[ident] for ident in waiting):
                self._held[:] = [report for report in self._held if report["group"] != call.get("group")]
        call["posts"] = posts

    def _hook_started(self, record: dict[str, Any], *, finished: bool = False) -> list[dict[str, Any]]:
        ident = _string(record, "tool_use_id")
        if not ident or record.get("clipped") or self._known(ident):
            return []
        data = record.get("tool_input")
        return self._started("hook", ident,
                             *_cursor_call(_string(record, "tool_name"), data if isinstance(data, dict) else {}),
                             finished=finished)

    def _known(self, ident: str) -> bool:
        return ident in self._open or ident in self._aliases or ident in self._closed

    def _call_id(self, ident: str) -> str:
        return self._aliases.get(ident, ident)

    def _ended(self, call_id: str, result: dict[str, Any]) -> dict[str, Any]:
        call = self._open.pop(call_id)
        self._closed.append(call_id)
        del self._closed[:-CURSOR_STATE_CAP]
        if call["key"] != _TASK_CALL:
            return {"type": "tool_call", "subtype": "completed", "call_id": call_id,
                    "tool_call": {call["key"]: {"args": call["args"], "result": result}}}
        output = result["error"]["message"] if "error" in result else result["success"]["content"]
        return {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call_id, "is_error": "error" in result, "content": output}]}}

    def _hook_finished(self, record: dict[str, Any], *, failed: bool) -> list[dict[str, Any]]:
        events = self._hook_started(record, finished=True)
        call_id = self._call_id(_string(record, "tool_use_id"))
        call = self._open.get(call_id)
        if call is None:
            return events
        group, data, output = call.get("group", ""), record.get("tool_input"), _string(record, "tool_output")
        exit_code = record["exit_code"] if type(record.get("exit_code")) is int else None
        shell = call["key"] == _SHELL_CALL
        own = _shell_output(output, "") if shell else output
        done = {"group": group, "call_id": call_id, "subagent_id": call.get("subagent_id"),
                "failed": failed and call["key"] == _TASK_CALL, "exit_code": exit_code,
                "text_id": _text_id(own) if own or _reports_streams(output) else None}
        printed = self._printed(done, call.get("reports")) if shell else {}
        terminal = _string(printed, "text") if "reports" in call or done["text_id"] is None else ""
        exit_code = printed.get("exit_code") if exit_code is None else exit_code
        refused, result = False, dict[str, dict[str, Any]]()
        if failed:
            message = "\n".join(filter(None, (_string(record, "error_message"), terminal)))
            result = {"error": {"message": message or _string(record, "failure_type") or "error"}}
            refused = (record.get("failure_type") == "permission_denied"
                       or call["key"] == _TASK_CALL and "subagent_id" not in call)
        elif call["key"] == _TASK_CALL and True in (call["args"].get("run_in_background"),
                                                    isinstance(data, dict) and data.get("run_in_background")):
            call["posts"] = False
            return [*events, *self._settle(group)]
        elif shell:
            result = {"success": {"stdout": _shell_output(output, terminal)}
                      | ({} if exit_code is None else {"exitCode": exit_code})}
        else:
            result = {"success": {"content": output}}
        if group and "reports" not in call and not refused:
            self._owed.append(done)
            del self._owed[:-CURSOR_STATE_CAP]
        return [*events, self._ended(call_id, result), *self._settle(group)]

    def _group(self, key: str, value: str) -> str:
        return _call_identity(key, value).hex()

    def _reported(self, call_id: str, group: str, report: dict[str, Any]) -> list[dict[str, Any]]:
        """Takes in a subagentStop or afterShellExecution, with a `call_id` only if the hook named its call."""
        if not call_id:
            self._held.append(report | {"group": group})
            del self._held[:-CURSOR_STATE_CAP]
            return self._settle(group)
        # The report itself can lack the type or command that the call is grouped by.
        group = next((done["group"] for done in self._owed if done["call_id"] == call_id), group)
        self._owed[:] = [done for done in self._owed if done["call_id"] != call_id]
        call = self._open.get(call_id)
        if call is None:
            return self._settle(group)
        return [*self._apply(call_id, report["failed"], [report]), *self._settle(call.get("group", group))]

    def _claims(self, group: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        """The held reports of `group`, and the ended and the open calls that can have made them.

        Hooks report in order, so a call that only the transcript shows counts only if no hook has named one."""
        held = [report for report in self._held if report["group"] == group]
        owed = [done for done in self._owed if done["group"] == group]
        waiting = [ident for ident, call in self._open.items() if call.get("group") == group and "reports" not in call]
        hooked = [ident for ident in waiting if "posts" in self._open[ident]]
        return held, owed, hooked or ([] if owed else waiting)

    def _printed(self, done: dict[str, Any], possible: list[dict[str, Any]] | None) -> dict[str, Any]:
        """What is certain of a shell call that is ending, from the `possible` reports of it or else the held ones."""
        if possible is None:
            held, owed, waiting = self._claims(done["group"])
            if not held or len(held) < len(waiting) + len(owed):
                return {}
            _, possible = _left_over(held, owed)
        fit = min(_mismatch(done, report) for report in possible)
        _, contradicted, *_ = fit
        return {} if contradicted else _agreed([report for report in possible if _mismatch(done, report) == fit])

    def _settle(self, group: str) -> list[dict[str, Any]]:
        """Matches the held reports of `group` with its calls, once each call that can have made one is accounted for."""
        held, owed, waiting = self._claims(group)
        if not held or not (owed or waiting) or len(held) < len(waiting) + len(owed):
            return []
        if len(waiting) > 1 and any(self._open[ident].get("posts", True) for ident in waiting):
            return []
        self._held[:] = [report for report in self._held if report["group"] != group]
        self._owed[:] = [done for done in self._owed if done["group"] != group]
        left, possible = _left_over(held, owed)
        return [event for ident, report in zip(waiting, left)
                for event in self._apply(ident, report["failed"], possible)]

    def _apply(self, call_id: str, failed: bool, possible: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Ends a call by the reports that can be its own, or leaves them for its postToolUse to choose from."""
        call, agreed = self._open[call_id], _agreed(possible)
        if call["key"] == _TASK_CALL:
            text = _string(agreed, "text")
            return [self._ended(call_id, {"error": {"message": text}} if failed else {"success": {"content": text}})]
        if len(agreed) == 2:
            return [self._ended(call_id, {"success": {"stdout": agreed["text"], "exitCode": agreed["exit_code"]}})]
        call["reports"] = possible
        return []

    def _shell_ran(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        """Cursor documents no exit code here, so the output waits for the postToolUse that has one."""
        report: dict[str, Any] = {"failed": False, "text": _string(record, "output")}
        if type(record.get("exit_code")) is int:
            report["exit_code"] = record["exit_code"]
        ident, command = _string(record, "tool_use_id") or _string(record, "tool_call_id"), _string(record, "command")
        started = self._hook_started({"tool_use_id": ident, "tool_name": "Shell", "tool_input": {"command": command}},
                                     finished=True) if command else []
        return [*started, *self._reported(self._call_id(ident), self._group(_SHELL_CALL, command), report)]

    def _subagent_started(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        kind, subagent_id = _string(record, "subagent_type"), _string(record, "subagent_id")
        ident = _string(record, "tool_call_id")
        events: list[dict[str, Any]] = []
        unnamed = [] if ident else [
            call_id for call_id, call in self._open.items() if call["key"] == _TASK_CALL
            and "subagent_id" not in call and call["args"].get("subagent_type") == kind]
        if unnamed:
            call_id = unnamed[0]
            self._unpaired[:] = [entry for entry in self._unpaired if entry[1:] != ["transcript", call_id]]
        else:
            ident = ident or subagent_id
            if ident and not self._known(ident):
                events = self._started("hook", ident, _TASK_CALL, {"subagent_type": kind})
            call_id = self._call_id(ident)
        call = self._open.get(call_id)
        if call is not None:
            group = self._group(_TASK_CALL, kind)
            unsure = len(unnamed) > 1 or unnamed and any(
                other.get("subagent_id") == "" and other["group"] == group for other in self._open.values())
            call["subagent_id"] = "" if unsure else subagent_id
            if kind or "group" not in call:
                call["group"] = group
            if not _string(record, "tool_call_id") and (events or "posts" not in call):
                self._hooked(call, False)
        return events

    def _subagent_stopped(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        call_id, subagent_id = self._call_id(_string(record, "tool_call_id")), _string(record, "subagent_id")
        group = self._group(_TASK_CALL, _string(record, "subagent_type"))
        if not call_id and subagent_id:
            named = {call["subagent_id"]: ident for ident, call in self._open.items() if "subagent_id" in call}
            named |= {done["subagent_id"]: done["call_id"] for done in self._owed if done["subagent_id"] is not None}
            # One that started without its id being tied to a call can be any of them.
            call_id = named.get(subagent_id, "" if "" in named else subagent_id)
            unsure = {call["group"] for call in (*self._open.values(), *self._owed) if call.get("subagent_id") == ""}
            if not _string(record, "subagent_type") and len(unsure) == 1:
                group = unsure.pop()
        return self._reported(call_id, group, {
            "failed": record.get("status") in ("error", "aborted"), "text": _string(record, "summary")})


def find_claude_transcript(config_dir: Path, cwd: str) -> Path | None:
    projects = config_dir / "projects"
    found = []
    for path in dict.fromkeys((cwd, os.path.realpath(cwd))):
        folder = projects / re.sub(r"[^A-Za-z0-9]", "-", path)
        if folder.is_dir() and folder.resolve().is_relative_to(projects.resolve()):
            found += [file for file in folder.glob("*.jsonl") if file.is_file() and not file.is_symlink()]
    return max(found, key=lambda file: (file.stat().st_mtime_ns, file.name), default=None)


def _claude_subagents(transcript: Path) -> list[Path]:
    folder = transcript.parent.resolve() / transcript.stem / "subagents"
    return sorted(file for file in folder.glob("agent-*.jsonl") if file.is_file() and file.resolve() == file)


def _claude_parent_call(transcript: Path) -> str | None:
    meta = transcript.with_suffix(".meta.json")
    try:
        if meta.is_symlink() or not meta.is_file():
            return None
        with meta.open("rb") as handle:
            data = _json_object(handle.read(_CLAUDE_META_MAX).decode("utf-8", "replace"))
    except OSError:
        return None
    call_id = _string(data or {}, "toolUseId")
    return call_id if _CLAUDE_CALL_ID.fullmatch(call_id) else None


def _is_cursor_session(projects: Path, file: Path) -> bool:
    path = file.resolve()
    if file.is_symlink() or not path.is_relative_to(projects) or path.suffix != ".jsonl":
        return False
    folders = path.relative_to(projects).parts[1:-1]
    return (folders[:1] == ("agent-transcripts",) and len(folders) <= 2 and folders[-1] != "subagents"
            and path.is_file())


def find_cursor_transcript(cursor_dir: Path, cwd: str, hint: str | None) -> Path | None:
    """The transcript a hook named, or else the newest one of this workspace.

    Read offsets are kept by path, so it is resolved: a transcript has one path however it was found."""
    projects = (cursor_dir / "projects").resolve()
    try:
        if hint and _is_cursor_session(projects, Path(hint)):
            return Path(hint).resolve()
    except (OSError, ValueError, RuntimeError):
        pass
    found = []
    for path in (cwd, os.path.realpath(cwd)):
        slug = path.strip("/").replace("/", "-")
        for name in (slug, slug.replace(".", "-")):
            folder = projects / name / "agent-transcripts"
            if folder.resolve() == folder:
                found += [file.resolve() for file in (*folder.glob("*.jsonl"), *folder.glob("*/*.jsonl"))
                          if _is_cursor_session(projects, file)]
    return max(found, key=lambda file: (file.stat().st_mtime_ns, file.name), default=None)


def _cursor_subagents(transcript: Path) -> list[Path]:
    flat = transcript.parent.name == "agent-transcripts"
    folder = (transcript.with_suffix("") if flat else transcript.parent) / "subagents"
    return sorted(file for file in folder.glob("*.jsonl") if file.is_file() and file.resolve() == file)


def _git(cwd: str, *args: str) -> bytes:
    return subprocess.run(["git", "-C", cwd, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=GIT_SECONDS, check=True).stdout


def _install_ignored(cwd: str, target: Path, content: bytes) -> bool:
    exclude = Path(cwd, os.fsdecode(_git(cwd, "rev-parse", "--git-path", "info/exclude").removesuffix(b"\n")))
    before = exclude.read_bytes() if exclude.exists() else None
    lines, rule = before or b"", b"/.cursor/hooks.json"
    if rule not in lines.splitlines():
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_bytes(lines + (b"\n" if lines and not lines.endswith(b"\n") else b"") + rule + b"\n")
    try:
        _git(cwd, "check-ignore", "-q", ".cursor/hooks.json")
    except (OSError, subprocess.SubprocessError):
        # A .gitignore can overrule the exclude file.
        if before is None:
            exclude.unlink()
        else:
            exclude.write_bytes(before)
        return False
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(content)
    return True


def install_cursor_hooks(config: Config, config_path: Path) -> bool:
    collector = [sys.executable, "-I", os.path.abspath(__file__), "hook"]
    content = json.dumps({"version": 1, "hooks": {
        event: [{"command": shlex.join([*collector, event, "--config", str(config_path)])}]
        for event in sorted(_HOOK_EVENTS)
    }}, indent=2).encode() + b"\n"
    target = Path(config.cwd) / ".cursor" / "hooks.json"
    try:
        if _git(config.cwd, "ls-files", "--", ".cursor/hooks.json"):
            return False
        if target.parent.is_symlink() or target.is_symlink() or target.exists() and target.read_bytes() != content:
            return False
        return _install_ignored(config.cwd, target, content)
    except (OSError, subprocess.SubprocessError):
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def post_multipart(url: str, fields: Mapping[str, str], key: str, body: bytes, timeout: float) -> bool:
    boundary = uuid.uuid4().hex
    form = "".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        for name, value in {**fields, "key": key}.items()
    )
    # S3 ignores every form field after `file`.
    form += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="batch.jsonl"\r\n'
             "Content-Type: application/x-ndjson\r\n\r\n")
    try:
        request = urllib.request.Request(
            url, data=form.encode() + body + f"\r\n--{boundary}--\r\n".encode(),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with _OPENER.open(request, timeout=timeout):
            return True
    except (OSError, HTTPException, ValueError):
        return False


@dataclass
class _ClaudeLine:
    path: Path
    mark: dict[str, Any]
    record: dict[str, Any] | None
    last_block: bool
    ended_message_id: str | None = None


def _claude_record(line: bytes) -> dict[str, Any] | None:
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else {}


def _message_id(record: dict[str, Any] | None) -> str:
    message = record.get("message") if record else None
    return _string(message, "id") if isinstance(message, dict) else ""


def _claude_lines(path: Path, mark: dict[str, Any] | None) -> Iterator[_ClaudeLine]:
    with path.open("rb") as handle:
        info = os.fstat(handle.fileno())
        if not mark or mark["ino"] != info.st_ino or mark["offset"] > info.st_size:
            mark = {"ino": info.st_ino, "offset": 0}
        handle.seek(mark["offset"])
        line = handle.readline()
        record = _claude_record(line) if line.endswith(b"\n") else None
        while line.endswith(b"\n"):
            mark = mark | {"offset": mark["offset"] + len(line)}
            timestamp = _string(record or {}, "timestamp")
            if timestamp:
                try:
                    when = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    mark["at"] = max(mark.get("at", -math.inf), when.timestamp())
                except (ValueError, OverflowError, OSError):
                    pass
            line = handle.readline()
            following = _claude_record(line) if line.endswith(b"\n") else None
            yield _ClaudeLine(path, mark, record, _message_id(record) != _message_id(following))
            record = following


@dataclass
class _Chunk:
    first_seq: int
    limit: int
    offset: int = 0
    events: list[bytes] = field(default_factory=list)
    size: int = 0
    dropped: int = 0
    drained: bool = True

    def add(self, events: list[dict[str, Any]]) -> bool:
        first = self.first_seq + len(self.events)
        encoded = [json.dumps({"seq": seq, "event": event}, ensure_ascii=False).encode("utf-8", "replace") + b"\n"
                   for seq, event in enumerate(events, first)]
        size = sum(map(len, encoded))
        if size > self.limit or len(encoded) > BATCH_MAX_EVENTS:
            raise ValueError("record exceeds batch limit")
        if self.size + size > self.limit or len(self.events) + len(encoded) > BATCH_MAX_EVENTS:
            self.drained = False
            return False
        self.events.extend(encoded)
        self.size += size
        return True


class Collector:
    def __init__(self, config: Config, environ: Mapping[str, str]) -> None:
        if environ.get("ORCH_TELEMETRY", "").strip().lower() == "counters":
            config = replace(config, counters_only=True)
        self.config = config
        self.batch_limit = min(config.max_bytes, BATCH_MAX_BYTES) - HEADER_ROOM
        self.redact = Redactor(config.url, config.fields, environ)
        self.claude_dir = Path(config.claude_config_dir or environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        self.cursor_dir = Path(config.cursor_dir or Path.home() / ".cursor")
        self.spool = str(Path(config.state_dir) / HOOK_SPOOL)
        self.state_path = Path(config.state_dir) / "state.json"
        self.state = CollectorState()
        if self.state_path.exists():
            self.state = CollectorState(**json.loads(self.state_path.read_text(encoding="utf-8")))
        self._restore_cursor(self.state.cursor)
        self.deadline = math.inf
        self.claude_parents: dict[str, str] = {}

    def _restore_cursor(self, state: dict[str, Any]) -> None:
        self.state.cursor = state
        self.cursor = CursorNormalizer(state, self.redact, counters_only=self.config.counters_only)

    def save(self) -> None:
        partial = self.state_path.with_suffix(".partial")
        partial.write_text(json.dumps(asdict(self.state)), encoding="utf-8")
        os.replace(partial, self.state_path)

    def _claude_files(self, session: Path) -> list[Path]:
        files = [session]
        for file in _claude_subagents(session):
            parent = self.claude_parents.get(str(file)) or self.redact(_claude_parent_call(file) or "")
            if parent:
                self.claude_parents[str(file)] = parent
                files.append(file)
        return files

    def _claude_events(self, line: _ClaudeLine, state: CollectorState) -> list[dict[str, Any]]:
        record = line.record
        if record is None:
            raise ValueError("invalid transcript record")
        parent = self.claude_parents.get(str(line.path))
        if (notification := claude_task_notification(record, self.redact)) is not None:
            pair = [notification["task_id"], notification["status"]]
            if pair in state.ended:
                state.ended.remove(pair)
                return []
            # A resumed subagent's notification names the SendMessage call, not the one that launched it.
            launches = {Path(file).stem: call_id for file, call_id in self.claude_parents.items()}
            if launch := launches.get(f"agent-{notification['task_id']}"):
                notification["tool_use_id"] = launch
            return [notification]
        counted = state.counted_calls
        event = normalize_claude_record(record, self.redact, counters_only=self.config.counters_only,
                                        counted_calls=counted)
        if parent is None and record.get("type") == "user":
            position = record.get("turnPosition")
            index = position.get("turnIndex") if isinstance(position, dict) else None
            if type(index) is int and index > state.turn_index:
                state.turns += index - state.turn_index
                state.turn_index = index
            elif event is not None:
                state.turns += 1
        if event is None:
            message = record.get("message")
            if (parent is not None and parent not in state.background and record.get("type") == "user"
                    and isinstance(message, dict) and isinstance(message.get("content"), str)):
                # The CLI prints a foreground subagent's prompt, so it counts as an event. Its text stays here.
                return [{"type": "user", "message": {"role": "user", "content": []}, "parent_tool_use_id": parent}]
            return []
        message = event["message"]
        if parent is not None:
            event["parent_tool_use_id"] = parent
            if event["type"] == "assistant" and record["message"].get("stop_reason") == "end_turn":
                if parent not in state.background:
                    message = {key: message[key] for key in ("id", "usage") if key in message}
                    message["content"] = []
                    event["message"] = message
                    event.pop("thinking_duration_ms", None)
                ident = message.get("id")
                task = self.redact(line.path.stem.removeprefix("agent-"))
                if (line.last_block and ident and ident != line.mark.get("end")
                        and _CLAUDE_CALL_ID.fullmatch(task)):
                    line.ended_message_id = ident
                    state.ended.append([task, "completed"])
                    del state.ended[:-_CLAUDE_TASK_CAP]
                    return [event, {"type": "system", "subtype": "task_notification", "task_id": task,
                                    "tool_use_id": parent, "status": "completed"}]
        elif state.model is None and event["type"] == "assistant":
            model = self.redact(_string(record["message"], "model"))
            state.model = model if _MODEL.fullmatch(model) else None
        for block in message["content"]:
            if block["type"] != "tool_use":
                continue
            if parent is None and block["name"] in ("Agent", "Task"):
                background = block["input"].get("run_in_background")
                if not isinstance(background, bool):
                    background = block["name"] == "Agent"
                if background:
                    state.background.append(block["id"])
                    del state.background[:-_CLAUDE_TASK_CAP]
            if self.config.counters_only and block["name"] == "Bash" and block["id"] not in counted:
                if _runs_tests(block["input"].get("command")):
                    counted.append(block["id"])
        return [event]

    def _drain_claude(self, session: Path, final: bool) -> bool:
        files = self._claude_files(session)
        while not self._interrupted():
            streams = (_claude_lines(path, self.state.files.get(str(path))) for path in files)
            pending = replace(self.state, files=self.state.files.copy())
            chunk = _Chunk(pending.next_seq, self.batch_limit)
            for line in heapq.merge(*streams, key=lambda row: row.mark.get("at", -math.inf)):
                candidate = replace(pending, counted_calls=pending.counted_calls.copy(),
                                    background=pending.background.copy(), ended=pending.ended.copy())
                try:
                    if not chunk.add(self._claude_events(line, candidate)):
                        break
                except (ValueError, RecursionError):
                    pending.dropped += 1
                else:
                    pending = candidate
                    if line.ended_message_id:
                        line.mark["end"] = line.ended_message_id
                pending.files[str(line.path)] = line.mark
            if not chunk.events and pending.files == self.state.files:
                return True
            self.state = pending
            if not chunk.events:
                self.save()
            elif not self._send(chunk.events, final=final and chunk.drained):
                return False
            if chunk.drained:
                return True
        return False

    def _hook_child(self, record: dict[str, Any]) -> str | None:
        """The subagent in whose session a hook fired, named as its transcript is, or None for the main session.

        A subagent's hook has the main conversation's `transcript_path` or none, so only its conversation_id tells it
        from its parent's. Cursor names a transcript after its conversation, so any other id than the main
        transcript's is a subagent's, even before that has a file. With no transcript yet, the first id is the main."""
        launches = record.get("event") in ("subagentStart", "subagentStop")
        launcher = _string(record, "parent_conversation_id") if launches else ""
        path = Path(_string(record, "transcript_path"))
        child = path.stem if path.parent.name == "subagents" else ""
        if path.name and not child:
            self.state.transcript_hint = str(path)
        conversation = launcher or child or _string(record, "conversation_id")
        if launches and conversation in (
                _string(record, "subagent_id"), Path(_string(record, "agent_transcript_path")).stem):
            return None  # The call that launched a subagent is its parent's.
        if child and not launcher:
            return child
        if not conversation:
            return None
        main = self.state.transcript_hint or find_cursor_transcript(self.cursor_dir, self.config.cwd, None)
        if main:
            self.state.main_conversation = Path(main).stem
        elif self.state.main_conversation is None:
            self.state.main_conversation = conversation
        return None if conversation == self.state.main_conversation else conversation

    def _cursor_events(self, path: Path, line: bytes, offset: int) -> list[dict[str, Any]]:
        record = json.loads(line)
        if str(path) != self.spool:
            return self.cursor.normalize_transcript(
                record, file_stem=path.stem, offset=offset,
                parent_tool_use_id=path.stem if path.parent.name == "subagents" else None)
        self.state.hooks_seen = True
        child = self._hook_child(record) if isinstance(record, dict) else None
        return self.cursor.normalize_hook(record, parent_tool_use_id=child)

    def _read(self, path: str) -> _Chunk:
        with open(path, "rb") as handle:
            info = os.fstat(handle.fileno())
            mark = self.state.files.get(path)
            resumes = mark is not None and mark["ino"] == info.st_ino and mark["offset"] <= info.st_size
            chunk = _Chunk(self.state.next_seq, self.batch_limit, mark["offset"] if mark and resumes else 0)
            self.state.files[path] = {"ino": info.st_ino, "offset": chunk.offset}
            handle.seek(chunk.offset)
            for line in handle:
                if not line.endswith(b"\n"):
                    break
                before = copy.deepcopy(self.state.cursor)
                try:
                    if not chunk.add(self._cursor_events(Path(path), line, chunk.offset)):
                        self._restore_cursor(before)
                        break
                except (ValueError, RecursionError):
                    self._restore_cursor(before)
                    chunk.dropped += 1
                chunk.offset += len(line)
        return chunk

    def _source(self) -> str:
        if self.state.hooks_seen:
            return "transcript+hooks"
        return "transcript" if self.state.active_path else "missing"

    def _send(self, events: list[bytes], *, final: bool = False) -> bool:
        state = self.state
        first, last = (state.next_seq, state.next_seq + len(events) - 1) if events else (0, 0)
        header = {
            "v": BATCH_VERSION, "job_id": self.config.job_id, "attempt": self.config.attempt,
            "harness": self.config.harness, "source": self._source(),
            "batch": state.next_batch, "first_seq": first, "last_seq": last, "final": final,
            "dropped": state.dropped,
        }
        if state.model is not None:
            header["model"] = state.model
        if state.turns:
            header["turns"] = state.turns
        state.outbox = {"key": f"{self.config.prefix}{first:010d}-{last:010d}.jsonl",
                        "body": b"".join((json.dumps(header).encode(), b"\n", *events)).decode()}
        state.next_seq += len(events)
        state.next_batch += 1
        state.final_queued = final
        return self._flush()

    def _flush(self) -> bool:
        if self.state.outbox is None:
            return True
        self.save()  # A lost reply or a restart must resend these events under this key.
        timeout = max(POLL_SECONDS, min(POST_SECONDS, self.deadline - time.monotonic()))
        if not post_multipart(self.config.url, self.config.fields, self.state.outbox["key"],
                              self.state.outbox["body"].encode(), timeout):
            return False
        self.state.outbox = None
        self.save()
        return True

    def _interrupted(self) -> bool:
        if self.deadline == math.inf:
            return _stop_path(self.config).exists()
        return time.monotonic() >= self.deadline

    def _drain(self, path: str, final: bool) -> bool:
        while not self._interrupted():
            chunk = self._read(path)
            mark = self.state.files[path]
            if chunk.offset == mark["offset"]:
                return True
            self.state.dropped += chunk.dropped
            mark["offset"] = chunk.offset
            if not chunk.events:
                self.save()
            elif not self._send(chunk.events, final=final and chunk.drained):
                return False
            if chunk.drained:
                return True
        return False

    def pump(self, *, final: bool = False) -> bool:
        try:
            if not self._flush():
                return False
            cursor = self.config.harness == "cursor"
            # Reading the spool can set the hint that the transcript is found by.
            if cursor and os.path.exists(self.spool) and not self._drain(self.spool, False):
                return False
            newest = (find_cursor_transcript(self.cursor_dir, self.config.cwd, self.state.transcript_hint) if cursor
                      else find_claude_transcript(self.claude_dir, self.config.cwd))
            active = self.state.active_path
            rotated = [Path(active)] if active and active != str(newest) and os.path.exists(active) else []
            for session in rotated + ([newest] if newest else []):
                self.state.active_path = str(session)
                if not cursor:
                    if not self._drain_claude(session, final and session == newest):
                        return False
                    continue
                files = [session, *_cursor_subagents(session)]
                for file in files:
                    if not self._drain(str(file), final and session == newest and file == files[-1]):
                        return False
            return True
        except OSError:
            return False

    def report_missing(self) -> bool:
        if self._source() != "missing" or self.state.missing_reported:
            return True
        self.state.missing_reported = True
        return self._send([])

    def finish(self, deadline: float) -> None:
        self.deadline = deadline
        while (self.state.outbox or not self.state.final_queued) and time.monotonic() < deadline:
            if not (self.pump(final=True) and (self.state.final_queued or self._send([], final=True))):
                time.sleep(POLL_SECONDS)


def _stop_path(config: Config) -> Path:
    return Path(config.state_dir) / "stop"


def _locked(lock: BinaryIO) -> bool:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _open_lock(config: Config) -> BinaryIO:
    Path(config.state_dir).mkdir(parents=True, exist_ok=True)
    return open(Path(config.state_dir) / "collector.lock", "ab")


def _claim(config: Config, config_path: Path, lock: BinaryIO) -> bool:
    if not _locked(lock):
        return False
    _stop_path(config).unlink(missing_ok=True)
    collector = Collector(config, os.environ)
    collector.state.final_queued = False
    collector.save()
    if config.harness == "cursor":
        install_cursor_hooks(config, config_path)
    return True


def _tail(config: Config) -> None:
    stop = _stop_path(config)
    signal.signal(signal.SIGTERM, lambda *_: stop.touch())
    collector = Collector(config, os.environ)
    missing_at = time.monotonic() + config.missing_after_s
    delay = config.interval_s
    while not stop.exists():
        ok = collector.pump() and (time.monotonic() < missing_at or collector.report_missing())
        delay = config.interval_s if ok else min(delay * 2, MAX_BACKOFF_SECONDS)
        wake = time.monotonic() + delay
        while time.monotonic() < wake and not stop.exists():
            time.sleep(POLL_SECONDS)
    collector.finish(time.monotonic() + FINAL_FLUSH_SECONDS)


def start(config: Config, config_path: Path) -> None:
    with _open_lock(config) as lock:
        if _claim(config, config_path, lock):
            subprocess.Popen(
                [sys.executable, "-I", os.path.abspath(__file__), "run", "--config", str(config_path),
                 "--lock-inherited"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, pass_fds=(lock.fileno(),),
            )


def run(config: Config, config_path: Path, lock_inherited: bool) -> None:
    if lock_inherited:
        _tail(config)
        return
    with _open_lock(config) as lock:
        if _claim(config, config_path, lock):
            _tail(config)


def stop(config: Config) -> None:
    deadline = time.monotonic() + STOP_SECONDS
    with _open_lock(config) as lock:
        _stop_path(config).touch()
        while not _locked(lock):
            if time.monotonic() >= deadline:
                return
            time.sleep(POLL_SECONDS)
        Collector(config, os.environ).finish(deadline)


def _read_hook_payload(stdin: BinaryIO) -> object:
    """The payload, or None if it is unusable. Reads stdin to its end, so Cursor never writes to a closed pipe."""
    raw = stdin.read(HOOK_STDIN_MAX)
    cut = False
    while stdin.read(64 * 1024):
        cut = True
    try:
        return None if cut else json.loads(raw)
    except (ValueError, RecursionError):
        return None


def _hook_line(record: dict[str, Any]) -> bytes:
    line = json.dumps(record, ensure_ascii=False).encode("utf-8", "replace") + b"\n"
    if len(line) <= HOOK_LINE_MAX:
        return line
    return _hook_line({name: record[name] for name in ("event", *_HOOK_ID_KEYS, *_HOOK_END_KEYS) if name in record}
                      | {"clipped": True})


def _append_to_spool(state_dir: str, line: bytes) -> None:
    Path(state_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(Path(state_dir) / HOOK_SPOOL, "ab", buffering=0) as spool:
        deadline = time.monotonic() + HOOK_LOCK_SECONDS
        while not _locked(spool):
            if time.monotonic() >= deadline:
                return
            time.sleep(HOOK_LOCK_POLL_SECONDS)
        end = spool.seek(0, os.SEEK_END)
        written = 0
        try:
            written = spool.write(line)
        finally:
            if written != len(line):
                spool.truncate(end)


def hook_main(argv: list[str]) -> int:
    """Spool one Cursor hook event. Cursor may block the agent on output or a non-zero exit, so there is neither."""
    try:
        os.umask(0o077)
        payload = _read_hook_payload(sys.stdin.buffer)
        mode = os.environ.get("ORCH_TELEMETRY", "").strip().lower()
        event = argv[0]
        if mode in _OFF or event not in _HOOK_EVENTS:
            return 0
        config = Config(**json.loads(Path(argv[argv.index("--config") + 1]).read_text(encoding="utf-8")))
        redact = Redactor(config.url, config.fields, os.environ)
        record = clean_hook_payload(event, payload, redact, config.counters_only or mode == "counters")
        _append_to_spool(config.state_dir, _hook_line(record))
    except BaseException:
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["hook"]:
        return hook_main(argv[1:])
    parser = argparse.ArgumentParser(description="Upload this session's transcript as telemetry batches.")
    parser.add_argument("command", choices=("start", "run", "stop"))
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--lock-inherited", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if os.environ.get("ORCH_TELEMETRY", "").strip().lower() in _OFF:
        return 0
    os.umask(0o077)
    try:
        config = Config(**json.loads(args.config.read_text(encoding="utf-8")))
        if args.command == "start":
            start(config, args.config.resolve())
        elif args.command == "run":
            run(config, args.config.resolve(), args.lock_inherited)
        else:
            stop(config)
    except Exception as exc:  # its message may hold the upload URL
        print(f"telemetry collector: {type(exc).__name__}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
