"""Turn a `codex exec` job's argv into a steerable `codex app-server` launch (#3220, #3284).

`orch job run` builds a Codex job's argv for `codex exec`, which takes no
input once it starts. `launch` turns that argv into `codex [-c k=v ...]
app-server --listen stdio://` plus the `thread/start` params (cwd, sandbox,
approvalPolicy, ephemeral: false) and the prompt, if one was given.

Each exec option has one row in OPTION_RULES. A row either maps the option
or refuses it; an option with no row is refused too, and the Refusal names it.

Nobody is there to answer an approval request during a job, so an approval
policy other than `never` is refused rather than carried.

Given a steer spool (#3287), CodexSteer polls it between reads. A nudge steers
the active turn, or starts a new turn when none is active or the steer fails;
stop interrupts the active turn and closes stdin.
"""

from __future__ import annotations

import io
import json
import os
import select
import threading
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import IntEnum
from functools import partial
from itertools import count
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, IO

from lib import steer_control
from lib.codex_sandbox import WORKSPACE_WRITE, exec_index
from lib.harnesses.claude_steer import SESSION_ENDED, Outcome, continuation
from lib.harnesses.codex import DRIVER
from lib.harnesses.codex_translate import Usage, translate
from lib.steer_control import SpoolReadError, SteerError, SteerRequest

if TYPE_CHECKING:
    from lib.job_run import Budget
    from lib.telemetry import Session

APP_SERVER = ("app-server", "--listen", "stdio://")
DEFAULT_SANDBOX = "read-only"
DEFAULT_APPROVAL = "never"
DANGER_FULL_ACCESS = "danger-full-access"
SANDBOXES = frozenset({DEFAULT_SANDBOX, WORKSPACE_WRITE, DANGER_FULL_ACCESS})
STDIN_PROMPT = "-"
NO_ACTIVE_TURN = -32600
EXEC_SUBCOMMANDS = frozenset({"resume", "review", "help"})


class Rank(IntEnum):
    """Where a sandbox or approval setting came from; as in lib/codex_sandbox.py,
    the highest rank wins and the last setting of that rank breaks a tie."""

    IMPLIED = 0
    CONFIG = 1
    FLAG = 2
    BYPASS = 3


def requested(owner: str, environment: Mapping[str, str]) -> bool:
    return owner == DRIVER.name and steer_control.SPOOL_ENV in environment


@dataclass(frozen=True)
class AppServerLaunch:
    argv: tuple[str, ...]
    thread: Mapping[str, object]
    prompt: str | None


@dataclass(frozen=True)
class Refusal:
    option: str
    reason: str

    def __str__(self) -> str:
        return f"steering off: {self.option} {self.reason}"


@dataclass(frozen=True)
class Effect:
    config: tuple[str, ...] = ()
    sandbox: tuple[Rank, str] | None = None
    approval: tuple[Rank, str] | None = None
    cd: str | None = None


@dataclass(frozen=True)
class Rule:
    takes_value: bool
    effect: Callable[[str], Effect | str] | None = None


def _config(value: str) -> Effect | str:
    key, _, raw = value.partition("=")
    key = key.strip()
    if key == "sandbox_mode":
        return _sandbox(_toml_value(raw), Rank.CONFIG, (value,))
    if key == "approval_policy":
        return _approval(_toml_value(raw), Rank.CONFIG, (value,))
    return Effect(config=(value,))


def _toml_value(raw: str) -> str:
    try:
        return str(tomllib.loads(f"v = {raw}")["v"])
    except tomllib.TOMLDecodeError:
        return raw.strip()


def _model(value: str) -> Effect:
    return Effect(config=(f"model={json.dumps(value)}",))


def _sandbox(value: str, rank: Rank = Rank.FLAG, config: tuple[str, ...] = ()) -> Effect | str:
    if value not in SANDBOXES:
        return f"names an unknown sandbox {value!r}"
    return Effect(config=config, sandbox=(rank, value))


def _approval(value: str, rank: Rank = Rank.FLAG, config: tuple[str, ...] = ()) -> Effect | str:
    if value != DEFAULT_APPROVAL:
        return f"asks for {value!r} approvals that nothing answers"
    return Effect(config=config, approval=(rank, value))


def _cd(value: str) -> Effect:
    return Effect(cd=value)


def _exec_only(_value: str) -> Effect:
    return Effect()


_FULL_AUTO = Effect(sandbox=(Rank.IMPLIED, WORKSPACE_WRITE))
_BYPASS = Effect(
    sandbox=(Rank.BYPASS, DANGER_FULL_ACCESS), approval=(Rank.BYPASS, DEFAULT_APPROVAL)
)
_REFUSED = Rule(takes_value=True)

OPTION_RULES: Mapping[str, Rule] = MappingProxyType(
    {
        "-c": Rule(True, _config),
        "--config": Rule(True, _config),
        "-m": Rule(True, _model),
        "--model": Rule(True, _model),
        "-s": Rule(True, _sandbox),
        "--sandbox": Rule(True, _sandbox),
        "-a": Rule(True, _approval),
        "--ask-for-approval": Rule(True, _approval),
        "--full-auto": Rule(False, lambda _value: _FULL_AUTO),
        "--dangerously-bypass-approvals-and-sandbox": Rule(False, lambda _value: _BYPASS),
        "--yolo": Rule(False, lambda _value: _BYPASS),
        "-C": Rule(True, _cd),
        "--cd": Rule(True, _cd),
        "--json": Rule(False, _exec_only),
        "--experimental-json": Rule(False, _exec_only),
        "--skip-git-repo-check": Rule(False, _exec_only),
        "--color": Rule(True, _exec_only),
        "--add-dir": _REFUSED,
        "-p": _REFUSED,
        "--profile": _REFUSED,
        "-i": _REFUSED,
        "--image": _REFUSED,
        "-o": _REFUSED,
        "--output-last-message": _REFUSED,
        "--output-schema": _REFUSED,
    }
)


def launch(exec_argv: Sequence[str], cwd: Path) -> AppServerLaunch | Refusal:
    argv = list(exec_argv)
    at = exec_index(argv)
    if at is None:
        return Refusal(argv[0] if argv else "", "is not a codex exec command")
    effects: list[Effect] = []
    words: list[str] = []
    index = 1
    while index < len(argv):
        part = argv[index]
        index += 1
        if index - 1 == at:
            continue
        if part == "--":
            words.extend(argv[index:])
            break
        if not part.startswith("-") or part == STDIN_PROMPT:
            if not words and part in EXEC_SUBCOMMANDS:
                return Refusal(part, "is an exec subcommand")
            words.append(part)
            continue
        name, value = _split(part)
        rule = OPTION_RULES.get(name)
        if rule is None:
            return Refusal(name, "is not an exec option steering knows")
        if rule.effect is None:
            return Refusal(name, "has no app-server form")
        if not rule.takes_value and value is not None:
            return Refusal(name, "takes no value")
        if rule.takes_value and value is None:
            if index == len(argv):
                return Refusal(name, "has no value")
            value = argv[index]
            index += 1
        effect = rule.effect(value or "")
        if isinstance(effect, str):
            return Refusal(name, effect)
        effects.append(effect)
    if len(words) > 1:
        return Refusal(words[1], "is a second prompt")
    cd = next((effect.cd for effect in reversed(effects) if effect.cd is not None), None)
    thread = {
        "cwd": os.path.normpath(cwd / cd) if cd is not None else str(cwd),
        "sandbox": _resolve([effect.sandbox for effect in effects], DEFAULT_SANDBOX),
        "approvalPolicy": _resolve([effect.approval for effect in effects], DEFAULT_APPROVAL),
        "ephemeral": False,
    }
    carried = tuple(word for effect in effects for setting in effect.config for word in ("-c", setting))
    prompt = words[0] if words and words[0] != STDIN_PROMPT else None
    return AppServerLaunch((argv[0], *carried, *APP_SERVER), MappingProxyType(thread), prompt)


def _split(part: str) -> tuple[str, str | None]:
    if part.startswith("--"):
        name, equals, value = part.partition("=")
        return name, value if equals else None
    if len(part) > 2 and part[:2] in OPTION_RULES:
        return part[:2], part[2:].removeprefix("=")
    return part, None


def _resolve(settings: list[tuple[Rank, str] | None], default: str) -> str:
    ranked = [setting for setting in settings if setting is not None]
    if not ranked:
        return default
    top = max(rank for rank, _ in ranked)
    return [value for rank, value in ranked if rank == top][-1]


@dataclass(frozen=True)
class ActiveTurn:
    id: str
    autonomous: bool


class ReplyError(ValueError):
    def __init__(self, message: object, code: object) -> None:
        super().__init__(message)
        self.code = code


def _encode_frame(frame: dict) -> bytes:
    return json.dumps(frame, separators=(",", ":")).encode() + b"\n"


class _PipeWriter:
    def __init__(self, stream: IO[bytes], *, nonblocking: bool) -> None:
        self._stream = stream
        self._fd: int | None = None
        self._buf = bytearray()
        self.broken = False
        if nonblocking:
            try:
                fd = stream.fileno()
            except (AttributeError, OSError, io.UnsupportedOperation):
                fd = None
            else:
                os.set_blocking(fd, False)
                self._fd = fd

    @property
    def pending(self) -> bool:
        return bool(self._buf) and not self.broken and not self._stream.closed

    @property
    def fd(self) -> int | None:
        return self._fd if self.pending else None

    def write(self, data: bytes) -> bool:
        if self._stream.closed or self.broken:
            return False
        if self._fd is None:
            try:
                self._stream.write(data)
                self._stream.flush()
            except BrokenPipeError:
                self.broken = True
                return False
            return True
        self._buf.extend(data)
        return self.flush()

    def flush(self, *, block: bool = False) -> bool:
        if self._fd is None or self._stream.closed or self.broken:
            return not self.broken
        while self._buf:
            if block:
                select.select([], [self._fd], [])
            try:
                wrote = os.write(self._fd, self._buf[:65536])
            except BlockingIOError:
                if block:
                    continue
                return True
            except OSError:
                self._buf.clear()
                self.broken = True
                return False
            if wrote == 0:
                self._buf.clear()
                self.broken = True
                return False
            del self._buf[:wrote]
        return True

    def close(self) -> None:
        self._buf.clear()
        with suppress(BrokenPipeError, OSError):
            self._stream.close()


def _result_id(result: dict, key: str) -> str:
    entity = result.get(key)
    ident = entity.get("id") if isinstance(entity, dict) else None
    if not isinstance(ident, str) or not ident:
        raise ValueError(f"missing {key} id in app-server reply")
    return ident


class CodexSteer:
    """One app-server conversation. Only the duplex thread updates protocol state."""

    def __init__(
        self, launch: AppServerLaunch, brief: str, session: Session, *, budget: Budget, spool: Path | None = None,
        job_id: str = "", log: Callable[[str], None] = print, poll_seconds: float = 1.0, retry_seconds: float = 5.0,
    ) -> None:
        self.launch = launch
        self.prompt = launch.prompt if launch.prompt is not None else brief
        self.session = session
        self.spool = spool
        self.job_id = job_id
        self.log = log
        self.poll_seconds = poll_seconds
        self.retry_seconds = retry_seconds
        self.budget = budget
        self.paused = False
        self.failure: str | None = None
        self.thread_id: str | None = None
        self.active_turn: ActiveTurn | None = None
        self._usage = Usage()
        self._ids = count(1)
        self._pending: dict[int, tuple[Callable[[dict], None], Callable[[ValueError], None]]] = {}
        self._starting = False
        self._start_autonomous = True
        self._reinterrupt: str | None = None
        self._interrupting = False
        self._pausing: list[SteerRequest] = []
        self._command: SteerRequest | None = None
        self._ended = False
        self._briefed = False
        self._early: dict[str, dict | None] = {}
        self._turn_done = False
        self._next_poll = 0.0
        self._last_poll_error: str | None = None
        self._failing_since: float | None = None
        self._handled: set[str] = set()
        self._awaiting: dict[str, SteerRequest] = {}
        self._deferred: list[Callable[[], None]] = []
        self._unacked: dict[str, Outcome] = {}
        self._ack_failing: set[str] = set()
        self._stdin: IO[bytes]
        self._events: IO[bytes]
        self._stdin_writer: _PipeWriter
        self._events_writer: _PipeWriter

    def run(self, stdin: IO[bytes], stdout: IO[bytes]) -> None:
        self._stdin = stdin
        self._stdin_writer = _PipeWriter(stdin, nonblocking=self.spool is not None)
        read_fd, write_fd = os.pipe()

        def consume() -> None:
            with os.fdopen(read_fd, "rb") as events:
                self.session.consume(events)

        reader = threading.Thread(target=consume, name="codex-telemetry", daemon=True)
        reader.start()
        try:
            with os.fdopen(write_fd, "wb", buffering=0) as self._events:
                self._events_writer = _PipeWriter(self._events, nonblocking=self.spool is not None)
                client = {"name": "factory-steer", "version": "1"}
                self._request("initialize", {"clientInfo": client}, self._initialized)
                for line in self._lines(stdout):
                    try:
                        frame = None if line is None else json.loads(line)
                    except (ValueError, RecursionError):
                        frame = None
                    if isinstance(frame, dict):
                        self._receive(frame)
                    self._step()
                if not self._ended:
                    self.failure = self.failure or "app-server exited mid-run"
                for request in list(self._awaiting.values()):
                    self._finish(request, "failed", "app-server exited before replying")
                self._on_stdout_eof()
                self._events_writer.flush(block=True)
        finally:
            self._close_stdin()
            self._on_stdout_eof()
            reader.join()
        self._drain()

    def _on_stdout_eof(self) -> None:
        pass

    def _drain(self) -> None:
        deadline = time.monotonic() + self.retry_seconds
        while not self._poll(force=True) or self._unacked:
            if time.monotonic() >= deadline:
                return
            time.sleep(self.poll_seconds)

    def _lines(self, stdout: IO[bytes]) -> Iterator[bytes | None]:
        if self.spool is None:
            yield from stdout
            return
        fd, buffer = stdout.fileno(), b""
        while True:
            self._events_writer.flush()
            self._flush_stdin()
            rlist = [] if self._events_writer.pending else [fd]
            wlist = [wfd for wfd in (self._events_writer.fd, self._stdin_writer.fd) if wfd is not None]
            timeout = self.poll_seconds if self._next_poll == 0.0 else max(0.0, self._next_poll - time.monotonic())
            readable, writable, _ = select.select(rlist, wlist, [], timeout)
            if writable:
                if self._events_writer.fd in writable:
                    self._events_writer.flush()
                if self._stdin_writer.fd in writable:
                    self._flush_stdin()
            if not readable:
                if not writable or self._next_poll == 0.0 or time.monotonic() >= self._next_poll:
                    yield None
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            *lines, buffer = (buffer + chunk).split(b"\n")
            yield from lines or [None]
        if buffer:
            yield buffer

    def _end(self) -> None:
        self._ended = True
        self._close_stdin()

    def _close_stdin(self) -> None:
        self._stdin_writer.close()

    def _flush_stdin(self) -> None:
        if not self._stdin_writer.flush():
            self._close_stdin()

    def _send(self, frame: dict) -> None:
        if not self._stdin.closed and not self._stdin_writer.write(_encode_frame(frame)):
            self._close_stdin()

    def _request(
        self, method: str, params: dict, reply: Callable[[dict], None],
        failed: Callable[[ValueError], None] | None = None,
    ) -> None:
        ident = next(self._ids)
        self._pending[ident] = (reply, failed or self._abort)
        self._send({"id": ident, "method": method, "params": params})

    def _abort(self, error: ValueError) -> None:
        self.failure = str(error)
        self._emit("error", {"error": {"message": str(error)}})
        self._close_stdin()

    def _initialized(self, _result: dict) -> None:
        self._send({"method": "initialized"})
        self._request("thread/start", dict(self.launch.thread), self._thread_started)

    def _thread_started(self, result: dict) -> None:
        self.thread_id = _result_id(result, "thread")
        self._emit("thread/start", result)
        self._start_brief()

    def _start_brief(self) -> None:
        if self.paused or self._starting or self.active_turn is not None:
            self._deferred.append(self._start_brief)
        else:
            self._briefed = True
            self._start_turn(self.prompt)

    def _start_turn(self, text: str, request: SteerRequest | None = None, *, autonomous: bool = True) -> None:
        self._starting = True
        self._start_autonomous = autonomous
        self._request(
            "turn/start", {"threadId": self.thread_id, "input": _text_input(text)},
            partial(self._turn_started, request, autonomous), partial(self._turn_refused, request),
        )

    def _turn_started(self, request: SteerRequest | None, autonomous: bool, result: dict) -> None:
        ident = _result_id(result, "turn")
        self._starting = False
        early, self._early = self._early, {}
        if ident not in early and (self.active_turn is None or self.active_turn.id != ident):
            self._activate(ActiveTurn(ident, autonomous))
        if request is not None:
            self._finish(request, "applied")
        if (params := early.get(ident)) is not None:
            self._turn_completed(ActiveTurn(ident, autonomous), params)
        self._undefer()

    def _turn_refused(self, request: SteerRequest | None, error: ValueError) -> None:
        self._starting = False
        self._early.clear()
        if request is None:
            self._abort(error)
        else:
            if request.op == "resume":
                self._hold(True)
            self._finish(request, "failed", str(error))
        self._undefer()

    def _activate(self, turn: ActiveTurn) -> None:
        self.active_turn = turn
        if self.paused and turn.autonomous:
            self._interrupt(turn.id)

    def _interrupt(self, turn_id: str) -> None:
        self._reinterrupt = None
        self._interrupting = True
        self._request(
            "turn/interrupt", {"threadId": self.thread_id, "turnId": turn_id},
            self._interrupted, partial(self._interrupt_refused, turn_id),
        )

    def _interrupted(self, _result: dict) -> None:
        self._interrupting = False

    def _interrupt_refused(self, turn_id: str, error: ValueError) -> None:
        self._interrupting = False
        running = self.paused and self.active_turn is not None and self.active_turn.id == turn_id
        if not running:
            return
        if isinstance(error, ReplyError) and error.code == NO_ACTIVE_TURN:
            self._reinterrupt = turn_id
        else:
            self._hold(False)
            self._settle_pause("failed", str(error))

    def _hold(self, paused: bool) -> None:
        if self.paused != paused:
            self.paused = paused
            (self.budget.pause if paused else self.budget.resume)()
            self.session.set_paused(paused)

    def _settle_pause(self, status: str, detail: str = "") -> None:
        pausing, self._pausing = self._pausing, []
        for request in pausing:
            self._finish(request, status, detail)

    def _turn_completed(self, turn: ActiveTurn, params: dict) -> None:
        self._emit("turn/completed", params)
        self.failure = _turn_failure(params)
        self._turn_done = self._turn_done or turn.autonomous
        if self.active_turn == turn:
            self.active_turn = None

    def _emit(self, method: str, params: dict) -> None:
        events, self._usage = translate(method, params, self._usage)
        for event in events:
            self._events_writer.write(_encode_frame(event))

    def _notification(self, method: str, params: dict) -> None:
        if params.get("threadId", self.thread_id) != self.thread_id:
            return
        if method != "turn/completed":
            self._emit(method, params)
        if self._reinterrupt is not None and self._reinterrupt in (params.get("turnId"), _turn_id(params)):
            if method == "turn/completed":
                self._reinterrupt = None
            else:
                self._interrupt(self._reinterrupt)
        if method not in ("turn/started", "turn/completed"):
            return
        try:
            ident = _result_id(params, "turn")
        except ValueError:
            return
        if method == "turn/started":
            if self.active_turn is None:
                self._activate(ActiveTurn(ident, self._start_autonomous or not self._starting))
        elif self.active_turn and self.active_turn.id == ident:
            self._turn_completed(self.active_turn, params)
            if self._starting:
                self._early[ident] = None
        elif self._starting:
            self._early[ident] = params

    def _receive(self, frame: dict) -> None:
        method = frame.get("method")
        if isinstance(method, str):
            if "id" in frame:
                self._send({"id": frame["id"], "error": {"code": -32601, "message": "Method not found"}})
            elif isinstance(params := frame.get("params", {}), dict):
                self._notification(method, params)
        elif type(frame.get("id")) is int and (handlers := self._pending.pop(frame["id"], None)):
            reply, failed = handlers
            try:
                if not isinstance(frame.get("result"), dict):
                    error = frame.get("error")
                    if not isinstance(error, dict):
                        raise ValueError("invalid app-server reply")
                    raise ReplyError(error.get("message"), error.get("code"))
                reply(frame["result"])
            except ValueError as exc:
                failed(exc)

    def _step(self) -> None:
        idle = self._idle()
        scanned = self._poll(force=idle)
        if self._pausing and not self._interrupting and self._reinterrupt is None and not (
            self._starting and self._start_autonomous and self.active_turn is None
        ):
            self._settle_pause("applied")
        if idle and self._idle() and (scanned or time.monotonic() - self._failing_since >= self.retry_seconds):
            self._end()

    def _idle(self) -> bool:
        return (
            self._turn_done and not self.paused and self.active_turn is None and not self._pending
            and not self._stdin.closed
        )

    def _ready(self, paused: bool) -> bool:
        if paused and self.active_turn is not None and self.active_turn.autonomous:
            return False
        return self.thread_id is not None and (self.active_turn is not None or not self._starting)

    def _poll(self, *, force: bool = False) -> bool:
        if self.spool is None:
            return True
        self._undefer()
        now = time.monotonic()
        if not force and now < self._next_poll:
            return True
        self._next_poll = now + self.poll_seconds
        requests, scanned = self._read_spool()
        for request in requests:
            if request.id not in self._handled:
                self._handled.add(request.id)
                self._admit(request)
        for request_id in list(self._unacked):
            self._ack(request_id)
        return scanned

    def _read_spool(self) -> tuple[list[SteerRequest], bool]:
        try:
            requests = steer_control.poll_requests(self.spool, self.job_id)
        except SpoolReadError as exc:
            self._poll_failed(exc)
            return list(exc.requests), False
        except (SteerError, OSError) as exc:
            self._poll_failed(exc)
            return [], False
        self._last_poll_error = None
        self._failing_since = None
        return requests, True

    def _poll_failed(self, exc: Exception) -> None:
        message = f"steer: spool poll failed: {exc}"
        if message != self._last_poll_error:
            self.log(message)
        self._last_poll_error = message
        if self._failing_since is None:
            self._failing_since = time.monotonic()

    def _admit(self, request: SteerRequest) -> None:
        if request.op != "stop" and self._command is not None:
            self._deferred.append(partial(self._admit, request))
        else:
            self._act(request)

    def _act(self, request: SteerRequest, paused: bool | None = None) -> None:
        paused = self.paused if paused is None else paused
        if self._stdin.closed:
            self._finish(request, *SESSION_ENDED)
        elif request.op == "nudge" and not self._ready(paused):
            self._deferred.append(partial(self._act, request, paused))
        elif request.op == "nudge":
            self._awaiting[request.id] = request
            self._nudge(request, paused)
        else:
            self._awaiting[request.id] = request
            if request.op != "stop":
                self._command = request
            outcome = OPS[request.op](self, request)
            if outcome is not None:
                self._finish(request, *outcome)

    def _undefer(self) -> None:
        deferred, self._deferred = self._deferred, []
        for action in deferred:
            action()

    def _finish(self, request: SteerRequest, status: str, detail: str = "") -> None:
        self._awaiting.pop(request.id, None)
        if self._command is request:
            self._command = None
        self.session.record_steer(request.actor, request.op, request.text, status, request.pin_to_pr)
        self._unacked[request.id] = (status, detail)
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

    def _nudge(self, request: SteerRequest, paused: bool) -> None:
        turn = self.active_turn
        if turn is None:
            self._start_nudge(request, paused)
        else:
            self._request(
                "turn/steer",
                {"threadId": self.thread_id, "expectedTurnId": turn.id, "input": _text_input(request.text or "")},
                lambda _result: self._finish(request, "applied"), lambda _error: self._start_nudge(request, paused),
            )

    def _start_nudge(self, request: SteerRequest, paused: bool) -> None:
        if self._stdin.closed:
            self._finish(request, *SESSION_ENDED)
        elif self._starting:
            self._awaiting.pop(request.id, None)
            self._deferred.append(partial(self._start_nudge, request, paused))
        else:
            self._awaiting[request.id] = request
            self._start_turn(request.text or "", request, autonomous=not (paused or self.paused))

    def _stop(self, _request: SteerRequest) -> Outcome:
        if self.active_turn is not None:
            params = {"threadId": self.thread_id, "turnId": self.active_turn.id}
            self._request("turn/interrupt", params, _ignore, _ignore)
        self._end()
        return ("applied", "")

    def _pause(self, request: SteerRequest) -> None:
        if not self.paused:
            self._hold(True)
            if self.active_turn is not None and self.active_turn.autonomous:
                self._interrupt(self.active_turn.id)
        self._pausing.append(request)

    def _resume(self, request: SteerRequest) -> Outcome | None:
        if not self.paused:
            return ("rejected", "not paused")
        self._hold(False)
        self._continue(request)
        return None

    def _continue(self, request: SteerRequest) -> None:
        self._awaiting.pop(request.id, None)
        if self._stdin.closed:
            self._finish(request, *SESSION_ENDED)
        elif not self._briefed or self._starting or self.active_turn is not None:
            self._deferred.append(partial(self._continue, request))
        else:
            self._awaiting[request.id] = request
            self._start_turn(continuation(request.text), request)


def _text_input(text: str) -> list[dict]:
    return [{"type": "text", "text": text, "text_elements": []}]


def _turn_id(params: dict) -> str | None:
    turn = params.get("turn")
    return turn.get("id") if isinstance(turn, dict) else None


def _turn_failure(params: dict) -> str | None:
    turn = params.get("turn")
    if not isinstance(turn, dict) or turn.get("status") != "failed":
        return None
    error = turn.get("error")
    return str(error.get("message") or "turn failed") if isinstance(error, dict) else "turn failed"


def _ignore(_value: object) -> None:
    pass


OPS: Mapping[str, Callable[[CodexSteer, SteerRequest], Outcome | None]] = MappingProxyType({
    "stop": CodexSteer._stop,
    "pause": CodexSteer._pause,
    "resume": CodexSteer._resume,
})
