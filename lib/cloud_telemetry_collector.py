"""Tail a cloud sandbox session's own transcript and upload it as telemetry batches.

A cloud brief ships this one file into the sandbox, so it imports only the standard library.
lib/cloud_telemetry.py parses what it uploads. Every command exits 0 on a telemetry failure.

    python3 -I cloud_telemetry_collector.py start|run|stop --config CONFIG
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
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from http.client import HTTPException
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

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
MIN_SECRET_LINE = 8
_FORM_ASSIGNMENT = re.compile(
    r"""(?i)\b((?:x-amz-(?:signature|credential|security-token)|awsaccesskeyid|signature)(?:\\?["'])?\s*[:=]\s*"""
    r"""|policy(?:\s*=\s*|\\?["']\s*:\s*))"""
    r"""(?:\\"[^"\n]*"?|"(?:[^"\\\n]|\\.)*"?|'(?:[^'\\\n]|\\.)*'?|(?:\[redacted\]|[^\s'"&,;}\])])+)"""
)

_USAGE_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
_INPUT_KEYS = ("command", "file_path", "notebook_path", "skill", "taskId", "status", "run_in_background",
               "subagent_type")
_PROSE_INPUT_KEYS = ("description", "subject", "activeForm")
_TODO_KEYS = ("content", "activeForm", "status")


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
    final_sent: bool = False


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
        plain = whole | {line for line in lines if len(line) >= MIN_SECRET_LINE}
        plain |= {_QUOTING.sub("", value) for value in plain}
        values = {
            variant for value in plain for variant in (
                value, quote(value, safe=""), quote(value), value.replace("/", r"\/"), json.dumps(value)[1:-1],
            )
        }
        self._values = re.compile("|".join(map(re.escape, sorted(values, key=len, reverse=True))))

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


def _tool_input(data: object, redact: Callable[[str], str], counters_only: bool) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    clean: dict[str, Any] = {}
    for name in _INPUT_KEYS if counters_only else _INPUT_KEYS + _PROSE_INPUT_KEYS:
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
    record: object, redact: Callable[[str], str], *, counters_only: bool = False,
) -> dict[str, Any] | None:
    """The stream-json event of a transcript record, or None for one that is never uploaded."""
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
                kept.append({
                    "type": "tool_result", "tool_use_id": str(block.get("tool_use_id")),
                    "is_error": bool(block.get("is_error")),
                    "content": _clip(redact(_output_text(block.get("content")))),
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
                "type": "tool_use", "id": str(block.get("id") or ""), "name": str(block.get("name") or ""),
                "input": _tool_input(block.get("input"), redact, counters_only),
            })
    event: dict[str, Any] = {"role": "assistant", "content": kept}
    if isinstance(message.get("id"), str):
        event["id"] = message["id"]
    if isinstance(message.get("usage"), dict):
        usage = {name: message["usage"].get(name) for name in _USAGE_KEYS}
        event["usage"] = {name: value for name, value in usage.items() if type(value) is int}
    return {"type": "assistant", "message": event}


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
        event = normalize_claude_record(json.loads(line), self.redact, counters_only=self.config.counters_only)
        if event is None:
            return None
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

    def _send(self, events: list[bytes], *, dropped: int = 0, final: bool = False) -> bool:
        state = self.state
        first, last = (state.next_seq, state.next_seq + len(events) - 1) if events else (0, 0)
        header = {
            "v": BATCH_VERSION, "job_id": self.config.job_id, "attempt": self.config.attempt,
            "harness": self.config.harness, "source": "transcript" if state.active_path else "missing",
            "batch": state.next_batch, "first_seq": first, "last_seq": last, "final": final,
            "dropped": state.dropped + dropped,
        }
        timeout = max(POLL_SECONDS, min(POST_SECONDS, self.deadline - time.monotonic()))
        if not post_multipart(self.config.url, self.config.fields, f"{self.config.prefix}{first:010d}-{last:010d}.jsonl",
                              b"".join((json.dumps(header).encode(), b"\n", *events)), timeout):
            return False
        state.next_seq += len(events)
        state.next_batch += 1
        state.final_sent = final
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
            if chunk.events and not self._send(chunk.events, dropped=chunk.dropped, final=final and chunk.drained):
                return False
            self.state.dropped += chunk.dropped
            mark["offset"] = chunk.offset
            self.save()
            if chunk.drained:
                return True
        return False

    def pump(self, *, final: bool = False) -> bool:
        try:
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
        self.state.missing_reported = self._send([])
        self.save()
        return self.state.missing_reported

    def finish(self, deadline: float) -> None:
        self.deadline = deadline
        while not self.state.final_sent and time.monotonic() < deadline:
            if self.pump(final=True) and (self.state.final_sent or self._send([], final=True)):
                self.save()
            else:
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
    collector.state.final_sent = False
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


def main(argv: list[str] | None = None) -> int:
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
