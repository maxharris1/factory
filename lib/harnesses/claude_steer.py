"""Claude stream-json input: stdin frames, the turn ledger and the stdout tee (#3280)."""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from lib import steer_control
from lib.harnesses.claude import DRIVER
from lib.steer_control import SpoolReadError, SteerError, SteerRequest

if TYPE_CHECKING:
    from lib.job_run import Budget
    from lib.telemetry import Session

ABORTED = "aborted_streaming"


def _frame(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode() + b"\n"


def user_frame(text: str) -> bytes:
    return _frame({"type": "user", "message": {"role": "user", "content": text}, "parent_tool_use_id": None})


def interrupt_frame(request_id: str) -> bytes:
    return _frame({"type": "control_request", "request_id": request_id, "request": {"subtype": "interrupt"}})


def continuation(text: str | None) -> str:
    resumed = "The operator resumed the job. Continue where you left off."
    return f"{resumed}\n\n{text}" if text and text.strip() else resumed


def requested(owner: str, environment: Mapping[str, str]) -> bool:
    return owner == DRIVER.name and steer_control.SPOOL_ENV in environment


def _claude_print(argv: Sequence[str]) -> bool:
    return bool(argv and os.path.basename(argv[0]) in ("claude", "claude-harness")
                and ("-p" in argv[1:] or "--print" in argv[1:]))


def streams_results(argv: Sequence[str]) -> bool:
    return _claude_print(argv) and (
        "--output-format=stream-json" in argv
        or ("--output-format", "stream-json") in zip(argv, argv[1:])
    )


def steer_argv(argv: Sequence[str]) -> list[str]:
    if not _claude_print(argv):
        return list(argv)
    kept, parts = [], iter(argv[1:])
    for part in parts:
        if part == "--input-format":
            next(parts, None)
        elif not part.startswith("--input-format="):
            kept.append(part)
    return [argv[0], "--input-format", "stream-json", *kept]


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

    def begin_steer(self) -> bool:
        with self._lock:
            self.steering = not self.closed
            return self.steering

    def follow_up(self) -> None:
        with self._lock:
            self.outstanding += 1
            self.steering = False

    def hold(self, paused: bool) -> bool | None:
        with self._lock:
            if self.closed:
                return None
            if self.paused == paused:
                return False
            self.paused = paused
            if not paused:
                self.outstanding += 1
            return True

    def close(self) -> None:
        with self._lock:
            self.closed = True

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
        self._line: list[bytes] = []

    def readline(self, size: int = -1) -> bytes:
        chunk = self._stream.readline(size)
        self._line.append(chunk)
        if chunk.endswith(b"\n") or not chunk:
            line = b"".join(self._line)
            self._line.clear()
            try:
                event = json.loads(line) if line.endswith(b"\n") else None
            except (ValueError, RecursionError):
                event = None
            if isinstance(event, dict):
                self._observe(event)
        return chunk


def tee_output(
    consume: Callable[[Tee], None], observe: Callable[[dict[str, Any]], object],
) -> Callable[[IO[bytes]], None]:
    return lambda pipe: consume(Tee(pipe, observe))


Outcome = tuple[str, str]
SESSION_ENDED: Outcome = ("rejected", "session ended")


@dataclass
class ClaudeSteer:
    brief: str | Callable[[], str]
    spool: Path
    job_id: str
    record_steer: Callable[[str, str, str | None, str, bool], None]
    log: Callable[[str], None]
    budget: Budget
    session: Session
    ledger: TurnLedger = field(default_factory=TurnLedger)
    poll_seconds: float = 0.5
    interrupt_wait: float = 2.0
    ack_retry_seconds: float = 5.0
    _stdin: IO[bytes] | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _last_poll_error: str | None = field(default=None, init=False, repr=False)
    _unacked: dict[str, Outcome] = field(default_factory=dict, init=False, repr=False)
    _ack_failing: set[str] = field(default_factory=set, init=False, repr=False)

    def feed(self, stdin: IO[bytes]) -> None:
        self._stdin = stdin
        self.ledger.wrote_user()
        try:
            brief = self.brief() if callable(self.brief) else self.brief
            self._write(user_frame(brief))
        except (OSError, ValueError) as exc:
            self.log(f"steer: brief write failed: {exc}")
            self._close()
        while not self.ledger.closed:
            self._drain()
            time.sleep(self.poll_seconds)
        self._drain()
        deadline = time.monotonic() + self.ack_retry_seconds
        while (self._unacked or self._last_poll_error) and time.monotonic() < deadline:
            time.sleep(self.poll_seconds)
            for request_id in self._unacked.keys() - self._drain():
                self._ack(request_id)

    def _drain(self) -> set[str]:
        requests = self._poll()
        for request in requests:
            self._apply(request)
        return {request.id for request in requests}

    def consume(self, stdout: IO[bytes]) -> None:
        try:
            tee_output(self.session.consume, self.observe)(stdout)
        finally:
            self._close(wait=False)  # Claude can exit without a result frame.

    def observe(self, event: dict[str, Any]) -> None:
        if self.ledger.observe(event):
            self._close()

    def _poll(self) -> list[SteerRequest]:
        try:
            requests = steer_control.poll_requests(self.spool, self.job_id)
        except SpoolReadError as exc:
            self._poll_failed(exc)
            return exc.requests
        except (SteerError, OSError) as exc:
            self._poll_failed(exc)
            return []
        self._last_poll_error = None
        return requests

    def _poll_failed(self, exc: Exception) -> None:
        message = f"steer: spool poll failed: {exc}"
        if message != self._last_poll_error:
            self.log(message)
        self._last_poll_error = message

    def _apply(self, request: SteerRequest) -> None:
        if request.id not in self._unacked:
            self._unacked[request.id] = self._run(request)
            self.record_steer(request.actor, request.op, request.text, self._unacked[request.id][0],
                              request.pin_to_pr)
        self._ack(request.id)

    def _ack(self, request_id: str) -> None:
        try:
            acked = steer_control.ack_request(self.spool, request_id, *self._unacked[request_id])
        except (SteerError, OSError) as exc:
            self._ack_failed(request_id, str(exc))
            return
        if not acked:
            self._ack_failed(request_id, "no pending request")
            return
        del self._unacked[request_id]
        self._ack_failing.discard(request_id)

    def _ack_failed(self, request_id: str, reason: str) -> None:
        if request_id not in self._ack_failing:
            self.log(f"steer: ack {request_id} failed: {reason}")
        self._ack_failing.add(request_id)

    def _run(self, request: SteerRequest) -> Outcome:
        try:
            return OPS[request.op](self, request)
        except ValueError:
            return SESSION_ENDED
        except OSError as exc:
            self._close()
            return ("failed", f"write failed: {exc}")

    def _nudge(self, request: SteerRequest) -> Outcome:
        if not self.ledger.begin_steer():
            return SESSION_ENDED
        try:
            self._interrupt(request)
        finally:
            self.ledger.follow_up()
        self._write(user_frame(request.text or ""))
        return ("applied", "")

    def _stop(self, request: SteerRequest) -> Outcome:
        if self.ledger.closed:
            return SESSION_ENDED
        self._interrupt(request)
        self._close()
        return ("applied", "")

    def _pause(self, request: SteerRequest) -> Outcome:
        changed = self.ledger.hold(True)
        if changed is None:
            return SESSION_ENDED
        if changed:
            self.budget.pause()
            self.session.set_paused(True)
            self._interrupt(request)
        return ("applied", "")

    def _resume(self, request: SteerRequest) -> Outcome:
        changed = self.ledger.hold(False)
        if changed is None:
            return SESSION_ENDED
        if not changed:
            return ("rejected", "not paused")
        self.budget.resume()
        self.session.set_paused(False)
        self._write(user_frame(continuation(request.text)))
        return ("applied", "")

    def _interrupt(self, request: SteerRequest) -> None:
        if self.ledger.outstanding == 0:
            return
        interrupt_id = f"interrupt-{request.id}"
        self.ledger.sent_interrupt(interrupt_id)
        self._write(interrupt_frame(interrupt_id))
        self.ledger.interrupt_acked.wait(self.interrupt_wait)

    def _write(self, data: bytes) -> None:
        with self._lock:
            self._stdin.write(data)
            self._stdin.flush()

    def _close(self, *, wait: bool = True) -> None:
        """Close Claude's stdin; with wait=False, skip it while a write holds the lock (#4358)."""
        self.ledger.closed = True
        if not self._lock.acquire(blocking=wait):
            return
        try:
            with contextlib.suppress(OSError, ValueError):
                if self._stdin is not None:
                    self._stdin.close()
        finally:
            self._lock.release()


OPS: Mapping[str, Callable[[ClaudeSteer, SteerRequest], Outcome]] = {
    "nudge": ClaudeSteer._nudge,
    "stop": ClaudeSteer._stop,
    "pause": ClaudeSteer._pause,
    "resume": ClaudeSteer._resume,
}
