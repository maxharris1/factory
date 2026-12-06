"""Turn a `codex exec` job's argv into a steerable `codex app-server` launch (#3220, #3284).

`orch job run` builds a Codex job's argv for `codex exec`, which takes no
input once it starts. `launch` turns that argv into `codex [-c k=v ...]
app-server --listen stdio://` plus the `thread/start` params (cwd, sandbox,
approvalPolicy, ephemeral: false) and the prompt, if one was given.

Each exec option has one row in OPTION_RULES. A row either maps the option
or refuses it; an option with no row is refused too, and the Refusal names it.

Nobody is there to answer an approval request during a job, so an approval
policy other than `never` is refused rather than carried.
"""

from __future__ import annotations

import json
import os
import threading
import tomllib
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import IntEnum
from itertools import count
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, IO

from lib.codex_sandbox import WORKSPACE_WRITE, exec_index
from lib.harnesses.codex_translate import Usage, translate

if TYPE_CHECKING:
    from lib.telemetry import Session

APP_SERVER = ("app-server", "--listen", "stdio://")
DEFAULT_SANDBOX = "read-only"
DEFAULT_APPROVAL = "never"
DANGER_FULL_ACCESS = "danger-full-access"
SANDBOXES = frozenset({DEFAULT_SANDBOX, WORKSPACE_WRITE, DANGER_FULL_ACCESS})
STDIN_PROMPT = "-"
EXEC_SUBCOMMANDS = frozenset({"resume", "review", "help"})


class Rank(IntEnum):
    """Where a sandbox or approval setting came from; as in lib/codex_sandbox.py,
    the highest rank wins and the last setting of that rank breaks a tie."""

    IMPLIED = 0
    CONFIG = 1
    FLAG = 2
    BYPASS = 3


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


def _write_frame(stream: IO[bytes], frame: dict) -> None:
    stream.write(json.dumps(frame, separators=(",", ":")).encode() + b"\n")
    stream.flush()


def _result_id(result: dict, key: str) -> str:
    entity = result.get(key)
    ident = entity.get("id") if isinstance(entity, dict) else None
    if not isinstance(ident, str) or not ident:
        raise ValueError(f"missing {key} id in app-server reply")
    return ident


class CodexSteer:
    """One app-server conversation. Only the duplex thread updates protocol state."""

    def __init__(self, launch: AppServerLaunch, brief: str, session: Session) -> None:
        self.launch = launch
        self.prompt = launch.prompt if launch.prompt is not None else brief
        self.session = session
        self.thread_id: str | None = None
        self.active_turn: ActiveTurn | None = None
        self._usage = Usage()
        self._ids = count(1)
        self._pending: dict[int, Callable[[dict], None]] = {}
        self._completions: dict[str, dict] = {}
        self._stdin: IO[bytes]
        self._events: IO[bytes]

    def run(self, stdin: IO[bytes], stdout: IO[bytes]) -> None:
        self._stdin = stdin
        read_fd, write_fd = os.pipe()

        def consume() -> None:
            with os.fdopen(read_fd, "rb") as events:
                self.session.consume(events)

        reader = threading.Thread(target=consume, name="codex-telemetry", daemon=True)
        reader.start()
        try:
            with os.fdopen(write_fd, "wb") as self._events:
                client = {"name": "factory-steer", "version": "1"}
                self._request("initialize", {"clientInfo": client}, self._initialized)
                for line in stdout:
                    try:
                        frame = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(frame, dict):
                        self._receive(frame)
        finally:
            self._close_stdin()
            reader.join()

    def _close_stdin(self) -> None:
        with suppress(BrokenPipeError):
            self._stdin.close()

    def _send(self, frame: dict) -> None:
        if not self._stdin.closed:
            try:
                _write_frame(self._stdin, frame)
            except BrokenPipeError:
                self._close_stdin()

    def _request(self, method: str, params: dict, reply: Callable[[dict], None]) -> None:
        ident = next(self._ids)
        self._pending[ident] = reply
        self._send({"id": ident, "method": method, "params": params})

    def _initialized(self, _result: dict) -> None:
        self._send({"method": "initialized"})
        self._request("thread/start", dict(self.launch.thread), self._thread_started)

    def _thread_started(self, result: dict) -> None:
        self.thread_id = _result_id(result, "thread")
        self._emit("thread/start", result)
        self._request("turn/start", {
            "threadId": self.thread_id, "input": [{"type": "text", "text": self.prompt, "text_elements": []}],
        }, self._turn_started)

    def _turn_started(self, result: dict) -> None:
        self.active_turn = ActiveTurn(_result_id(result, "turn"), autonomous=True)

    def _emit(self, method: str, params: dict) -> None:
        events, self._usage = translate(method, params, self._usage)
        for event in events:
            _write_frame(self._events, event)

    def _notification(self, method: str, params: dict) -> None:
        if params.get("threadId", self.thread_id) != self.thread_id:
            return
        if method == "turn/completed":
            try:
                ident = _result_id(params, "turn")
            except ValueError:
                return
            # A fast turn can finish before turn/start returns its id.
            if self._pending or (self.active_turn and self.active_turn.id == ident):
                self._completions[ident] = params
        else:
            self._emit(method, params)

    def _receive(self, frame: dict) -> None:
        method = frame.get("method")
        if isinstance(method, str):
            if "id" in frame:
                self._send({"id": frame["id"], "error": {"code": -32601, "message": "Method not found"}})
            elif isinstance(params := frame.get("params", {}), dict):
                self._notification(method, params)
        elif type(frame.get("id")) is int:
            reply = self._pending.pop(frame["id"], None)
            if reply is None:
                return
            try:
                if not isinstance(frame.get("result"), dict):
                    error = frame.get("error")
                    raise ValueError(error.get("message") if isinstance(error, dict) else "invalid app-server reply")
                reply(frame["result"])
            except ValueError as exc:
                self._emit("error", {"error": {"message": str(exc)}})
                self._close_stdin()

        turn = self.active_turn
        if turn and turn.id in self._completions and not self._pending:
            self._emit("turn/completed", self._completions.pop(turn.id))
            self._completions.clear()
            self.active_turn = None
            if turn.autonomous:
                self._close_stdin()
