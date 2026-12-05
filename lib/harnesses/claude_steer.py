"""Claude stream-json input: stdin frames, the turn ledger and the stdout tee (#3280)."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import IO, Any

ABORTED = "aborted_streaming"


def _frame(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode() + b"\n"


def user_frame(text: str) -> bytes:
    return _frame({"type": "user", "message": {"role": "user", "content": text}, "parent_tool_use_id": None})


def interrupt_frame(request_id: str) -> bytes:
    return _frame({"type": "control_request", "request_id": request_id, "request": {"subtype": "interrupt"}})


def steer_argv(argv: Sequence[str]) -> list[str]:
    cmd = list(argv)
    if not cmd or os.path.basename(cmd[0]) not in ("claude", "claude-harness"):
        return cmd
    rest = cmd[1:]
    if "-p" not in rest and "--print" not in rest:
        return cmd
    if any(part == "--input-format" or part.startswith("--input-format=") for part in rest):
        return cmd
    return [cmd[0], "--input-format", "stream-json", *rest]


@dataclass
class TurnLedger:
    outstanding: int = 0
    paused: bool = False
    steering: bool = False
    closed: bool = False
    pending_interrupt: str | None = None
    interrupt_acked: threading.Event = field(default_factory=threading.Event)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def wrote_user(self) -> None:
        with self._lock:
            self.outstanding += 1

    def sent_interrupt(self, request_id: str) -> None:
        with self._lock:
            self.pending_interrupt = request_id
            self.interrupt_acked.clear()

    def observe(self, event: Mapping[str, Any]) -> bool:
        """True exactly once: when Claude's stdin should close."""
        with self._lock:
            kind = event.get("type")
            if kind == "control_response":
                response = event.get("response")
                if isinstance(response, Mapping) and self.pending_interrupt is not None \
                        and response.get("request_id") == self.pending_interrupt:
                    self.pending_interrupt = None
                    self.interrupt_acked.set()
                return False
            if kind != "result":
                return False
            self.outstanding = max(0, self.outstanding - 1)
            close = (event.get("terminal_reason") != ABORTED and self.outstanding == 0
                     and not self.paused and not self.steering and not self.closed)
            self.closed = self.closed or close
            return close


class Tee:
    def __init__(self, stream: IO[bytes], observe: Callable[[dict[str, Any]], object]) -> None:
        self._stream = stream
        self._observe = observe
        self._mid_line = False

    def readline(self, size: int = -1) -> bytes:
        chunk = self._stream.readline(size)
        whole = chunk.endswith(b"\n")
        if whole and not self._mid_line:
            try:
                event = json.loads(chunk)
            except (ValueError, RecursionError):
                event = None
            if isinstance(event, dict):
                self._observe(event)
        self._mid_line = bool(chunk) and not whole
        return chunk


def tee_output(
    consume: Callable[[Tee], None], observe: Callable[[dict[str, Any]], object],
) -> Callable[[IO[bytes]], None]:
    return lambda pipe: consume(Tee(pipe, observe))
