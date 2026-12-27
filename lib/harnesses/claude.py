"""Claude Code CLI harness driver (E2-1)."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from typing import Any

from lib.harnesses import AccountIsolation, SignInSpec, StreamFlags, register

CLAUDE_BG_WAIT_ENV = "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"
CLAUDE_SECURE_STORAGE_ENV = "CLAUDE_SECURESTORAGE_CONFIG_DIR"
THOUGHT_DISPLAY = "--thinking-display"
CLAUDE_EVENTS = frozenset({"system", "assistant", "user", "result"})


class ClaudeDriver:
    name: str = "claude"
    bot_user: str = "claude-bot"
    skills_dir: str = ".claude/skills"
    end_events: frozenset[str] = frozenset({"result"})
    wrapper_binaries: frozenset[str] = frozenset({"claude-harness"})

    def family_for_model(self, model: str | None) -> str | None:
        return "anthropic"

    def account_isolation(self) -> AccountIsolation | None:
        return AccountIsolation(
            "CLAUDE_CONFIG_DIR",
            ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
        )

    def extra_env(self) -> Mapping[str, str]:
        return {CLAUDE_BG_WAIT_ENV: "0"}

    def dropped_account_env(self) -> tuple[str, ...]:
        return (CLAUDE_SECURE_STORAGE_ENV,)

    def signin_spec(self) -> SignInSpec:
        return SignInSpec(
            login_command="claude auth login --claudeai",
            logout_command="claude auth logout",
            flow="paste_code",
            url_pattern=(
                r"https://(?:claude\.com|claude\.ai)/(?:cai/)?oauth/authorize"
                r"(?:\?(?:z-[A-Za-z0-9_-]{32,128}|(?!z-)[A-Za-z0-9._~%&=+-]*))?"
            ),
        )

    def matches_binary(self, basename: str) -> bool:
        return basename == "claude"

    def stream_flags(self, argv: Sequence[str], bot_harness: str | None = None) -> StreamFlags:
        cmd = list(argv)
        if not cmd:
            return StreamFlags(cmd, None, False, "empty command")
        name = os.path.basename(cmd[0])
        rest = cmd[1:]
        wrapper = name != "claude"
        harness = None if wrapper else "claude"
        if wrapper and not (rest and rest[0].startswith("-")):
            return StreamFlags(cmd, None, False, "wrapper does not pass harness options")
        if "-p" not in rest and "--print" not in rest:
            return StreamFlags(cmd, harness, False, "not print mode")
        if any(part == "--output-format" or part.startswith("--output-format=") for part in rest):
            return StreamFlags(cmd, harness, False, "output format already set")
        extra = ["--output-format", "stream-json"]
        if "--verbose" not in rest:
            extra.append("--verbose")
        return StreamFlags(
            [cmd[0], *extra, *rest],
            "claude",
            True,
            "claude wrapper" if wrapper else "claude",
        )

    def thought_flags(self, argv: Sequence[str]) -> list[str]:
        cmd = list(argv)
        options = cmd[: cmd.index("--")] if "--" in cmd else cmd
        if "-p" not in options and "--print" not in options:
            return cmd
        if any(part.partition("=")[0] == THOUGHT_DISPLAY for part in options):
            return cmd
        pairs = list(zip(options, options[1:]))
        if "--output-format=stream-json" in options:
            at = options.index("--output-format=stream-json") + 1
        elif ("--output-format", "stream-json") in pairs:
            at = pairs.index(("--output-format", "stream-json")) + 2
        else:
            return cmd
        if options[at : at + 1] == ["--verbose"]:
            at += 1
        return [*cmd[:at], THOUGHT_DISPLAY, "summarized", *cmd[at:]]

    def event_kind(self, event: Mapping[str, Any]) -> object:
        return event.get("type")

    def handles_event(self, kind: object) -> bool:
        return isinstance(kind, str) and kind in CLAUDE_EVENTS

    def parse_event(self, summary: Any, kind: str, event: dict[str, Any], now: float) -> None:
        summary._claude(kind, event, now)

    def probe_usage(self, payload: object, now: float) -> list[Any]:
        from lib import usage_readings

        if isinstance(payload, (bytes, bytearray)):
            return usage_readings.parse_get_usage(bytes(payload), now)
        return usage_readings.parse_rate_limit_event(payload, now)

    def handoff_marker(self, event: Mapping[str, Any]) -> str | None:
        if event.get("type") != "result" or event.get("terminal_reason") == "aborted_streaming":
            return None
        text = event.get("result")
        return text if isinstance(text, str) else None


DRIVER = ClaudeDriver()
register(DRIVER)
