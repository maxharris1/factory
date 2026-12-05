from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from typing import Any

from lib.handoff_marker import recover_glued_marker
from lib.harnesses import AccountIsolation, SignInSpec, StreamFlags, register

CURSOR_BINARIES = frozenset({"cursor-agent", "agent"})
CURSOR_EVENTS = frozenset({"system", "assistant", "user", "tool_call", "thinking", "result"})

_MODEL_FAMILIES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("claude", "opus", "sonnet", "haiku", "fable"), "anthropic"),
    (("gpt", "codex", "o1", "o3", "o4"), "openai"),
    (("gemini",), "google"),
    (("grok",), "xai"),
)


class CursorDriver:
    name: str = "cursor"
    bot_user: str = "cursor-bot"
    skills_dir: str = ".cursor/skills"
    end_events: frozenset[str] = frozenset({"result"})
    wrapper_binaries: frozenset[str] = frozenset()

    def family_for_model(self, model: str | None) -> str | None:
        if not model:
            return None
        lowered = model.strip().lower()
        for prefixes, family in _MODEL_FAMILIES:
            if any(lowered.startswith(prefix) for prefix in prefixes):
                return family
        return None

    def account_isolation(self) -> AccountIsolation | None:
        # CURSOR_CONFIG_DIR moves cli-config.json only; on Linux auth.json lives
        # under $XDG_CONFIG_HOME/cursor/ (or $HOME/.config/cursor/). Isolating
        # HOME + XDG_* + CURSOR_CONFIG_DIR lets a device run unlimited Cursor
        # accounts under one cursor-bot OS user.
        return AccountIsolation(
            "CURSOR_CONFIG_DIR",
            ("CURSOR_API_KEY", "CURSOR_AUTH_TOKEN"),
            mode="isolated_home",
            config_dir_subpath=".cursor",
        )

    def extra_env(self) -> Mapping[str, str]:
        return {}

    def dropped_account_env(self) -> tuple[str, ...]:
        return ()

    def signin_spec(self) -> SignInSpec:
        return SignInSpec(
            login_command="cursor-agent login",
            logout_command="cursor-agent logout",
            flow="device_approval",
            url_pattern=(
                r"https://(?:www\.)?(?:cursor\.com|authenticator\.cursor\.sh)"
                r"/[A-Za-z0-9._~/%+-]+(?:\?[A-Za-z0-9._~%&=+-]*)?"
            ),
        )

    def matches_binary(self, basename: str) -> bool:
        return basename in CURSOR_BINARIES

    def stream_flags(self, argv: Sequence[str], bot_harness: str | None = None) -> StreamFlags:
        cmd = list(argv)
        if not cmd:
            return StreamFlags(cmd, None, False, "empty command")
        name = os.path.basename(cmd[0])
        rest = cmd[1:]
        wrapper = not self.matches_binary(name)
        harness = None if wrapper else "cursor"
        if wrapper and not (rest and rest[0].startswith("-")):
            return StreamFlags(cmd, None, False, "wrapper does not pass harness options")
        if "-p" not in rest and "--print" not in rest:
            return StreamFlags(cmd, harness, False, "not print mode")
        if any(part == "--output-format" or part.startswith("--output-format=") for part in rest):
            return StreamFlags(cmd, harness, False, "output format already set")
        extra = ["--output-format", "stream-json"]
        return StreamFlags(
            [cmd[0], *extra, *rest],
            "cursor",
            True,
            "cursor wrapper" if wrapper else "cursor",
        )

    def event_kind(self, event: Mapping[str, Any]) -> object:
        return event.get("type")

    def handles_event(self, kind: object) -> bool:
        return isinstance(kind, str) and kind in CURSOR_EVENTS

    def parse_event(self, summary: Any, kind: str, event: dict[str, Any], now: float) -> None:
        summary._cursor(kind, event, now)

    def probe_usage(self, payload: object, now: float) -> list[Any]:
        return []

    def handoff_marker(self, event: Mapping[str, Any]) -> str | None:
        if event.get("type") != "result":
            return None
        text = event.get("result")
        return (recover_glued_marker(text) or text) if isinstance(text, str) else None


DRIVER = CursorDriver()
register(DRIVER)
