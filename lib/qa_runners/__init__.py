"""The vendor-neutral interface a QA lane coordinator starts cloud agents through (#784).

A runner is one vendor. lib/qa_cloud.py talks only to this interface, so it
never knows which vendor runs a lane. A Lane carries no secret value: its
environment_name is the name of the vendor's QA environment, never its contents.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from lib.machines_yml import MachinesConfig
    from lib.qa_runners.pool import AccountStateReader

AgentStatus = Literal["running", "ended"]
ActivityKind = Literal["assistant"]


@dataclass(frozen=True)
class Lane:
    lane_id: str
    brief: str = field(repr=False)
    repo: str
    base_ref: str
    environment_name: str
    model: str | None
    commits: tuple[str, ...] = ()
    model_params: tuple[tuple[str, str], ...] = ()
    # The brief without optional extras. A runner sends it when ``brief`` is over its own message limit.
    smaller_brief: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Launched:
    agent_id: str
    url: str
    served_by: str | None = field(default=None, compare=False)
    # True when the runner returned a session an earlier launch call started, False on a fresh send.
    adopted: bool | None = field(default=None, compare=False)
    served_account: str | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class AgentInfo:
    machine: str
    version: str


@dataclass(frozen=True)
class ActivityEntry:
    id: str
    kind: ActivityKind
    text: str = field(repr=False)


class LaunchError(Exception):
    pass


class RunnerOutage(LaunchError):
    pass


def uncertain_submission(exc: RunnerOutage) -> RunnerOutage:
    """Tag an outage raised after the launch request may have reached the provider."""
    vars(exc)["_submission_uncertain"] = True
    return exc


def submission_uncertain(exc: Exception) -> bool:
    return isinstance(exc, RunnerOutage) and getattr(exc, "_submission_uncertain", False) is True


@contextmanager
def keeping_uncertain(may_have_sent: bool) -> Iterator[None]:
    """A failure in this block cannot rule out a session that an earlier send may have started."""
    try:
        yield
    except Exception as exc:
        if not may_have_sent or submission_uncertain(exc):
            raise
        raise uncertain_submission(RunnerOutage(str(exc) or type(exc).__name__)) from None


class UsageLimit(LaunchError):
    pass


class ForecastFull(UsageLimit):
    """No pooled account's usage forecast fits the job. Raised before anything is submitted."""


class LaunchFailed(LaunchError):
    pass


class Runner(Protocol):
    def launch(self, lane: Lane) -> Launched:
        """Launching the same lane_id twice returns the first agent."""

    # Optional: recover(lane) -> Launched | None finds an earlier launch of the lane for cleanup and never sends.
    # None means nothing was submitted.

    def status(self, agent_id: str) -> AgentStatus: ...

    def stop(self, agent_id: str) -> None:
        """Stopping an agent that has ended is not an error."""

    def describe(self, agent_id: str) -> AgentInfo: ...

    def ping(self) -> str:
        """Returns the runner's version; raises LaunchError when the runner cannot launch."""


_REGISTRY: dict[str, Callable[..., Runner]] = {}
_ACCEPTS_ACCOUNT_STATES: set[str] = set()
_FOR_HOST: dict[str, Callable[[MachinesConfig, AccountStateReader | None], Runner]] = {}


def register(
    name: str,
    factory: Callable[..., Runner],
    *,
    accepts_account_states: bool = False,
    for_host: Callable[[MachinesConfig, AccountStateReader | None], Runner] | None = None,
) -> None:
    _REGISTRY[name] = factory
    if accepts_account_states:
        _ACCEPTS_ACCOUNT_STATES.add(name)
    else:
        _ACCEPTS_ACCOUNT_STATES.discard(name)
    if for_host is not None:
        _FOR_HOST[name] = for_host


def registered() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))


def create(name: str, account_states: AccountStateReader | None = None) -> Runner:
    try:
        factory = _REGISTRY[name]
    except KeyError:
        raise KeyError(f"no QA runner named {name!r}") from None
    if name in _ACCEPTS_ACCOUNT_STATES:
        return factory(account_states=account_states)
    return factory()


def create_for_host(
    name: str, machines: MachinesConfig | None, account_states: AccountStateReader | None = None
) -> Runner:
    if machines is None or name not in _FOR_HOST:
        return create(name, account_states)
    return _FOR_HOST[name](machines, account_states)


from lib.qa_runners.pool import (  # noqa: E402, F401
    AccountPool,
    AccountState,
    AccountStateReader,
    AccountTarget,
    EnvironmentMap,
    parse_environment_map,
    pools,
)

from lib.qa_runners import claude_cloud as _claude_cloud  # noqa: E402, F401
from lib.qa_runners import cursor_cloud as _cursor_cloud  # noqa: E402, F401
from lib.qa_runners import local_docker as _local_docker  # noqa: E402, F401
