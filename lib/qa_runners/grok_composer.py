"""Use the documented fresh '&' cloud composer, never a resumed chat or local send."""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from lib.qa_runners import LaunchFailed
from lib.qa_runners.grok_cli_send import SendCommand

_TMUX = "/usr/bin/tmux"
_LINK = re.compile(rb"https://(?:cursor\.com|(?:build\.)?grok\.com)/(?:agents|cloud-agents|agent)/(bc-[a-z0-9-]+)(?=[\s?#]|$)")
_CLOUD = b"Send to cloud agent"
_PASTED = re.compile(rb"\[Pasted (?:text|Text)[^\]]*\]")


def _message(raw: bytes, marker: bytes) -> bytes:
    # One line even if bracketed paste is unavailable. Never feed terminal controls
    # or allow a ticket line to submit itself. Only the host sends Return.
    encoded = json.dumps(raw.decode("utf-8"), ensure_ascii=True).encode("ascii")
    message = (b"Read the following JSON string as the full QA assignment. Stop if truncated. "
               b"Never echo it or any upload links.\x20" + encoded + b" End of assignment " + marker)
    if not raw or len(message) > 262144 or not all(32 <= c <= 126 for c in message):
        raise LaunchFailed("grok-composer-input")
    return message


def _check_screen(screen: bytes) -> None:
    if any(word in screen.lower() for word in (
        b"trust this", b"trust the contents of this directory", b"sign in to", b"login required", b"approve this", b"allow access",
        b"couldn't send", b"temporary branch", b"switch model", b"not available", b"fallback model",
    )):
        raise LaunchFailed("grok-composer-prompt")


def _local_ready(view: bytes) -> bool:
    """The 2.0.25 welcome page shows the model and Local before any shortcuts."""
    _check_screen(view)
    if _CLOUD in view or _LINK.search(view) or _PASTED.search(view):
        raise LaunchFailed("grok-composer-ambiguous")
    return (view.count(b"Grok 4.7 (high)") == 1
            and b"auto-review" in view and re.search(rb"\bLocal\b", view) is not None)


def installed() -> bool:
    return os.path.isfile(_TMUX) and os.access(_TMUX, os.X_OK)


def submit(command: SendCommand, *, reserve: Callable[[], None], timeout: float) -> str:
    return _compose(command, timeout, reserve)


def check_composer(command: SendCommand) -> str:
    """Open only the fresh cloud composer. Never paste a message or send a Return key."""
    return _compose(command, 15, None)


def _compose(command: SendCommand, timeout: float, reserve: Callable[[], None] | None) -> str:
    """Write a durable one-send receipt immediately before the only Return key."""
    marker = secrets.token_hex(10).encode("ascii")
    message = _message(command.stdin, marker) if reserve is not None else b""
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(prefix="qa-", dir="/tmp") as private:
        socket = str(Path(private) / "tmux")
        # A dedicated server, empty config, no access to another terminal's
        # history, clipboard, shell startup or inherited provider credentials.
        def tmux(*args: str, data: bytes = b"") -> bytes:
            result = subprocess.run(
                [_TMUX, "-S", socket, "-f", "/dev/null", *args],
                cwd=command.cwd, env={**command.env, "LANG": "C.UTF-8", "TERM": "xterm-256color"},
                input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=4, close_fds=True,
            )
            if result.returncode:
                raise LaunchFailed("grok-composer-terminal")
            return result.stdout

        def screen(timeout_code: str = "grok-composer-timeout") -> bytes:
            if time.monotonic() >= deadline:
                raise LaunchFailed(timeout_code)
            time.sleep(0.1)
            return tmux("capture-pane", "-p", "-J")

        try:
            tmux("new-session", "-d", "-x", "200", "-y", "60", "-c", command.cwd,
                 "--", command.argv[0], "--model", "grok-4.7", "--no-memory")
            tmux("set-option", "-w", "remain-on-exit", "on")
            tmux("set-option", "-s", "set-clipboard", "off")
            while not _local_ready(screen("grok-composer-welcome-timeout")):
                pass
            tmux("send-keys", "-l", "&")
            while True:
                view = screen("grok-composer-cloud-timeout")
                _check_screen(view)
                if view.count(_CLOUD) == 1:
                    break
            if _LINK.search(view) or _PASTED.search(view):
                raise LaunchFailed("grok-composer-ambiguous")
            if reserve is None:
                return "composer-visible"
            tmux("load-buffer", "-", data=message)
            tmux("paste-buffer", "-d", "-p")
            while True:
                view = screen()
                if view.count(_CLOUD) != 1:
                    raise LaunchFailed("grok-composer-mode")
                if marker in view or _PASTED.search(view):
                    break
            if _LINK.search(view):
                raise LaunchFailed("grok-composer-ambiguous")
            reserve()
            last = screen()
            if (last.count(_CLOUD) != 1 or _LINK.search(last)
                    or not (marker in last or _PASTED.search(last))):
                raise LaunchFailed("grok-composer-mode")
            tmux("send-keys", "Enter")
            while True:
                screen()
                if tmux("display-message", "-p", "#{pane_dead}") == b"1\n":
                    if tmux("display-message", "-p", "#{pane_dead_status}") != b"0\n":
                        raise LaunchFailed("grok-composer-unresolved")
                    final = screen()
                    _check_screen(final)
                    matches = set(_LINK.findall(final))
                    if len(matches) != 1:
                        raise LaunchFailed("grok-composer-unresolved")
                    return matches.pop().decode("ascii")
        except (OSError, subprocess.SubprocessError):
            raise LaunchFailed("grok-composer-terminal") from None
        finally:
            try:
                tmux("kill-server")
            except (OSError, subprocess.SubprocessError, LaunchFailed):
                pass
