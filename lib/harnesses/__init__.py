"""Pluggable harness driver protocol and registry (E2-1).

Centralizes per-harness metadata and hooks (CLI stream flags, stream-JSON event
dispatch, handoff marker extraction, account-home isolation, usage probing,
skills directory, and default model family) so adding Cursor, Gemini, or future
harnesses does not scatter ``if harness == ...`` branches across the codebase.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal, NamedTuple, Protocol, runtime_checkable


IsolationMode = Literal["config_dir", "isolated_home"]
SignInFlow = Literal["paste_code", "device_approval", "localhost_callback"]


class SignInSpec(NamedTuple):
    """Per-harness interactive broker sign-in specification."""

    login_command: str
    logout_command: str
    flow: SignInFlow
    url_pattern: str
    code_pattern: str | None = None


class AccountIsolation(NamedTuple):
    """Per-harness isolated account home env var, token vars to strip, and isolation mode.

    ``config_dir`` sets ``home`` directly to the account folder (e.g. CLAUDE_CONFIG_DIR,
    CODEX_HOME). ``isolated_home`` isolates the process under a per-account synthetic
    ``HOME`` and ``XDG_*`` hierarchy (applied after login-shell profile init) so CLIs
    that ignore custom config env vars (Cursor, Gemini/agy, and future CLIs) can run
    unlimited accounts per machine. When ``config_dir_subpath`` is set in
    ``isolated_home`` mode, ``home`` is also pointed at ``<account_home>/<subpath>``.
    """

    home: str
    tokens: tuple[str, ...]
    mode: IsolationMode = "config_dir"
    config_dir_subpath: str | None = None


class StreamFlags(NamedTuple):
    """Result of augmenting a harness CLI argv with structured stream flags."""

    argv: list[str]
    harness: str | None
    added: bool
    reason: str


@runtime_checkable
class HarnessDriver(Protocol):
    """Contract implemented by every supported CLI harness driver."""

    name: str
    bot_user: str
    skills_dir: str
    end_events: frozenset[str]
    wrapper_binaries: frozenset[str]

    def family_for_model(self, model: str | None) -> str | None:
        """Model family owned by this harness (e.g. 'anthropic', 'openai', 'google')."""
        ...

    def account_isolation(self) -> AccountIsolation | None:
        """Isolated account home variable and token env vars to scrub, or None."""
        ...

    def extra_env(self) -> Mapping[str, str]:
        """Additional static env vars required for unattended runs."""
        ...

    def dropped_account_env(self) -> tuple[str, ...]:
        """Extra env vars dropped when running from an isolated account home."""
        ...

    def matches_binary(self, basename: str) -> bool:
        """True when argv[0]'s basename is this harness's own CLI binary."""
        ...

    def stream_flags(self, argv: Sequence[str], bot_harness: str | None = None) -> StreamFlags:
        """Return ``StreamFlags`` with structured JSON stream flags injected if applicable."""
        ...

    def event_kind(self, event: Mapping[str, Any]) -> object:
        """The stream event's kind as this harness names it."""
        ...

    def handles_event(self, kind: object) -> bool:
        """True when a stream event of this ``event_kind`` belongs to this driver."""
        ...

    def parse_event(self, summary: Any, kind: str, event: dict[str, Any], now: float) -> None:
        """Update a telemetry ``Summary`` with one parsed stream-JSON event."""
        ...

    def probe_usage(self, payload: object, now: float) -> list[Any]:
        """Parse usage readings from a harness-native probe payload or stream event."""
        ...

    def handoff_marker(self, event: Mapping[str, Any]) -> str | None:
        """Extract final assistant message text carrying ``ORCH-HANDOFF:``, or None."""
        ...


_REGISTRY: dict[str, HarnessDriver] = {}


def register(driver: HarnessDriver) -> None:
    """Register (or replace) a harness driver under ``driver.name``."""
    if not isinstance(driver.name, str) or not driver.name.strip():
        raise ValueError("driver.name must be a non-empty string")
    _REGISTRY[driver.name] = driver


def get(name: str) -> HarnessDriver:
    """Return the registered driver for ``name``, raising ``KeyError`` if unknown."""
    try:
        return _REGISTRY[name]
    except KeyError:
        raise KeyError(f"no harness driver registered for {name!r}") from None


def find(name: str | None) -> HarnessDriver | None:
    """Return the registered driver for ``name``, or None if not registered."""
    if not name:
        return None
    return _REGISTRY.get(name)


def takes_harness_flags(name: str | None, basename: str) -> bool:
    """True when a command whose argv[0] has this basename is ``name``'s own binary or its known wrapper."""
    driver = find(name)
    return driver is not None and (driver.matches_binary(basename) or basename in driver.wrapper_binaries)


def all_drivers() -> tuple[HarnessDriver, ...]:
    """Return all registered drivers in deterministic name order."""
    return tuple(_REGISTRY[name] for name in sorted(_REGISTRY))


def registered_names() -> tuple[str, ...]:
    """Return all registered harness names sorted alphabetically."""
    return tuple(sorted(_REGISTRY))


def driver_for_bot(bot: str) -> HarnessDriver | None:
    """Return the registered driver owning ``bot`` (e.g. ``claude-bot``), or None."""
    for driver in _REGISTRY.values():
        if driver.bot_user == bot:
            return driver
    return None


def driver_for_command(basename: str, bot_harness: str | None = None) -> HarnessDriver | None:
    """Resolve the driver for an invocation by binary basename first, then bot harness."""
    for driver in all_drivers():
        if driver.matches_binary(basename):
            return driver
    return find(bot_harness)


def signin_spec_for(name: str | None) -> SignInSpec | None:
    """Return the SignInSpec for ``name``, or None if the driver does not support broker sign-in."""
    driver = find(name)
    if driver is None:
        return None
    fn = getattr(driver, "signin_spec", None)
    return fn() if callable(fn) else None


# Register built-in drivers when the package is imported.
from lib.harnesses import claude as _claude  # noqa: E402, F401
from lib.harnesses import codex as _codex  # noqa: E402, F401
from lib.harnesses import cursor as _cursor  # noqa: E402, F401
from lib.harnesses import gemini as _gemini  # noqa: E402, F401
