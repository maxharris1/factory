"""Tail a cloud sandbox session's own transcript and upload it as telemetry batches.

A cloud brief ships this one file into the sandbox, so it imports only the standard library.
lib/cloud_telemetry.py parses what it uploads. Every command exits 0 on a telemetry failure.

    python3 -I cloud_telemetry_collector.py start|run|stop --config CONFIG
    python3 -I cloud_telemetry_collector.py hook EVENT --config CONFIG
"""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import asdict, dataclass, field, replace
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
_HOOK_FILES_MAX = 100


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
    interval_s: float = 1.0
    max_bytes: int = BATCH_MAX_BYTES
    missing_after_s: float = 60.0
    counters_only: bool = False


@dataclass
class CollectorState:
    next_seq: int = 1
    next_batch: int = 1
    active_path: str | None = None
    files: dict[str, dict[str, int]] = field(default_factory=dict)
    dropped: int = 0
    missing_reported: bool = False
    final_queued: bool = False
    counted_calls: list[str] = field(default_factory=list)
    outbox: dict[str, str] | None = None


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
                ident, output = str(block.get("tool_use_id")), redact(_output_text(block.get("content")))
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
                "type": "tool_use", "id": str(block.get("id") or ""),
                "name": redact(str(block.get("name") or "")),
                "input": _tool_input(block.get("input"), redact, counters_only),
            })
    event: dict[str, Any] = {"role": "assistant", "content": kept}
    if isinstance(message.get("id"), str):
        event["id"] = message["id"]
    if isinstance(message.get("usage"), dict):
        usage = {name: message["usage"].get(name) for name in _USAGE_KEYS}
        event["usage"] = {name: value for name, value in usage.items() if type(value) is int}
    return {"type": "assistant", "message": event}


def _hook_counts(output: str) -> str:
    """`_counts_only` of a hook output, which Cursor may send as a JSON object of streams."""
    try:
        streams = json.loads(output)
    except ValueError:
        streams = None
    if isinstance(streams, dict):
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
    return record


def find_claude_transcript(config_dir: Path, cwd: str) -> Path | None:
    projects = config_dir / "projects"
    found = []
    for path in dict.fromkeys((cwd, os.path.realpath(cwd))):
        folder = projects / re.sub(r"[^A-Za-z0-9]", "-", path)
        if folder.is_dir() and folder.resolve().is_relative_to(projects.resolve()):
            found += [file for file in folder.glob("*.jsonl") if file.is_file() and not file.is_symlink()]
    return max(found, key=lambda file: (file.stat().st_mtime_ns, file.name), default=None)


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
class _Chunk:
    offset: int
    events: list[bytes] = field(default_factory=list)
    dropped: int = 0
    drained: bool = True


class Collector:
    def __init__(self, config: Config, environ: Mapping[str, str]) -> None:
        if environ.get("ORCH_TELEMETRY", "").strip().lower() == "counters":
            config = replace(config, counters_only=True)
        self.config = config
        self.redact = Redactor(config.url, config.fields, environ)
        self.claude_dir = Path(config.claude_config_dir or environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        self.state_path = Path(config.state_dir) / "state.json"
        self.state = CollectorState()
        if self.state_path.exists():
            self.state = CollectorState(**json.loads(self.state_path.read_text(encoding="utf-8")))
        self.deadline = math.inf

    def save(self) -> None:
        partial = self.state_path.with_suffix(".partial")
        partial.write_text(json.dumps(asdict(self.state)), encoding="utf-8")
        os.replace(partial, self.state_path)

    def _event_line(self, line: bytes, seq: int) -> bytes | None:
        counted = self.state.counted_calls
        event = normalize_claude_record(json.loads(line), self.redact, counters_only=self.config.counters_only,
                                        counted_calls=counted)
        if event is None:
            return None
        if self.config.counters_only:
            for block in event["message"]["content"]:
                if block["type"] == "tool_use" and block["name"] == "Bash" and block["id"] not in counted:
                    if _runs_tests(block["input"].get("command")):
                        counted.append(block["id"])
        return json.dumps({"seq": seq, "event": event}, ensure_ascii=False).encode("utf-8", "replace") + b"\n"

    def _read(self, path: str) -> _Chunk:
        room = limit = min(self.config.max_bytes, BATCH_MAX_BYTES) - HEADER_ROOM
        with open(path, "rb") as handle:
            info = os.fstat(handle.fileno())
            mark = self.state.files.get(path)
            resumes = mark is not None and mark["ino"] == info.st_ino and mark["offset"] <= info.st_size
            chunk = _Chunk(mark["offset"] if mark and resumes else 0)
            self.state.files[path] = {"ino": info.st_ino, "offset": chunk.offset}
            handle.seek(chunk.offset)
            for line in handle:
                if not line.endswith(b"\n"):
                    break
                try:
                    event = self._event_line(line, self.state.next_seq + len(chunk.events))
                    usable = event is None or len(event) <= limit
                except (ValueError, RecursionError):
                    usable = False
                if not usable:
                    chunk.dropped += 1
                elif event is not None:
                    if len(event) > room or len(chunk.events) == BATCH_MAX_EVENTS:
                        chunk.drained = False
                        break
                    room -= len(event)
                    chunk.events.append(event)
                chunk.offset += len(line)
        return chunk

    def _send(self, events: list[bytes], *, final: bool = False) -> bool:
        state = self.state
        first, last = (state.next_seq, state.next_seq + len(events) - 1) if events else (0, 0)
        header = {
            "v": BATCH_VERSION, "job_id": self.config.job_id, "attempt": self.config.attempt,
            "harness": self.config.harness, "source": "transcript" if state.active_path else "missing",
            "batch": state.next_batch, "first_seq": first, "last_seq": last, "final": final,
            "dropped": state.dropped,
        }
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
            self.state.active_path = path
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
            found = find_claude_transcript(self.claude_dir, self.config.cwd) if self.config.harness == "claude" else None
            newest = str(found) if found else None
            active = self.state.active_path
            if active and active != newest and os.path.exists(active) and not self._drain(active, False):
                return False
            if newest and not self._drain(newest, final):
                return False
            self.state.active_path = newest or active
            return True
        except OSError:
            return False

    def report_missing(self) -> bool:
        if self.state.active_path or self.state.missing_reported:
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


def _claim(config: Config, lock: BinaryIO) -> bool:
    if not _locked(lock):
        return False
    _stop_path(config).unlink(missing_ok=True)
    collector = Collector(config, os.environ)
    collector.state.final_queued = False
    collector.save()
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
        if _claim(config, lock):
            subprocess.Popen(
                [sys.executable, "-I", os.path.abspath(__file__), "run", "--config", str(config_path),
                 "--lock-inherited"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, pass_fds=(lock.fileno(),),
            )


def run(config: Config, lock_inherited: bool) -> None:
    if lock_inherited:
        _tail(config)
        return
    with _open_lock(config) as lock:
        if _claim(config, lock):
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
    return _hook_line({name: record[name] for name in ("event", *_HOOK_ID_KEYS) if name in record} | {"clipped": True})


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
            run(config, args.lock_inherited)
        else:
            stop(config)
    except Exception as exc:  # its message may hold the upload URL
        print(f"telemetry collector: {type(exc).__name__}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
