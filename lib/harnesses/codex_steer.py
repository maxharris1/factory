"""Turn a `codex exec` job's argv into a steerable `codex app-server` launch (#3220).

`orch job run` builds a Codex job's argv for `codex exec`, which takes no
input once it starts. `launch` turns that argv into `codex [-c k=v ...]
app-server --listen stdio://` plus the `thread/start` params (cwd, sandbox,
approvalPolicy, ephemeral: false) and the prompt, if one was given.

Each exec option has one row in OPTION_RULES. A row either maps the option
or refuses it; an option with no row is refused too. A Refusal names the
option, so the job runs plain `codex exec` and says why: a flag is never
dropped without a row that says it only shapes exec's own output.

The sandbox and approval policy resolve as lib/codex_sandbox.py resolves
the sandbox: a bypass flag beats an explicit flag, which beats `-c`, which
beats `--full-auto`; the last one of the same rank wins.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from lib.codex_sandbox import WORKSPACE_WRITE, exec_index

APP_SERVER = ("app-server", "--listen", "stdio://")
DEFAULT_SANDBOX = "read-only"
DEFAULT_APPROVAL = "never"
DANGER_FULL_ACCESS = "danger-full-access"
STDIN_PROMPT = "-"

IMPLIED, CONFIG, FLAG, BYPASS = range(4)

_SETTING = re.compile(r"""^\s*([A-Za-z0-9_.-]+)\s*=\s*(['"]?)(.*?)\2\s*$""")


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
    sandbox: tuple[int, str] | None = None
    approval: tuple[int, str] | None = None
    cd: str | None = None


@dataclass(frozen=True)
class Rule:
    takes_value: bool
    effect: Callable[[str], Effect] | None = None


def _config(value: str) -> Effect:
    match = _SETTING.match(value)
    key, setting = (match.group(1), match.group(3)) if match else (None, "")
    return Effect(
        config=(value,),
        sandbox=(CONFIG, setting) if key == "sandbox_mode" else None,
        approval=(CONFIG, setting) if key == "approval_policy" else None,
    )


def _model(value: str) -> Effect:
    return Effect(config=(f"model={json.dumps(value)}",))


def _sandbox(value: str) -> Effect:
    return Effect(sandbox=(FLAG, value))


def _approval(value: str) -> Effect:
    return Effect(approval=(FLAG, value))


def _cd(value: str) -> Effect:
    return Effect(cd=value)


def _ignored(_value: str) -> Effect:
    return Effect()


_FULL_AUTO = Effect(sandbox=(IMPLIED, WORKSPACE_WRITE))
_BYPASS = Effect(sandbox=(BYPASS, DANGER_FULL_ACCESS), approval=(BYPASS, DEFAULT_APPROVAL))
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
        "--json": Rule(False, _ignored),
        "--experimental-json": Rule(False, _ignored),
        "--skip-git-repo-check": Rule(False, _ignored),
        "--color": Rule(True, _ignored),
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
    """The app-server launch for a `codex exec` argv, or why it has none."""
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
        effects.append(rule.effect(value or ""))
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
        return part[:2], part[2:]
    return part, None


def _resolve(settings: list[tuple[int, str] | None], default: str) -> str:
    ranked = [setting for setting in settings if setting is not None]
    if not ranked:
        return default
    top = max(rank for rank, _ in ranked)
    return [value for rank, value in ranked if rank == top][-1]
