from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Generic, Protocol, TypeVar

from lib.qa_runners import ForecastFull, LaunchFailed, UsageLimit

T = TypeVar("T")
R = TypeVar("R")

ACCOUNT_ID = re.compile(r"^(?!\.\.?$)[A-Za-z0-9._-]{1,64}$")


@dataclass(frozen=True)
class AccountTarget(Generic[T]):
    account: str
    target: T


@dataclass(frozen=True)
class AccountState:
    score: float = 0.0
    paused: bool = False
    signed_in: bool = True
    limited: bool = False
    running: int = 0
    recent_placements: int = 0
    last_placed_at: tuple[float, int] = (0.0, 0)
    admissible: bool = True

    @property
    def eligible(self) -> bool:
        return self.signed_in and not self.paused and not self.limited

    @property
    def paced(self) -> bool:
        return self.signed_in and not self.paused and not self.admissible


class AccountStateReader(Protocol):
    def __call__(self, accounts: Sequence[str], project: str | None = None) -> Mapping[str, AccountState]:
        """With a project, ``admissible`` says whether its next job fits the account's usage forecast."""


EnvironmentMap = Mapping[str, str | tuple[AccountTarget[str], ...]]


def _nonblank(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _valid_account(value: object) -> bool:
    return isinstance(value, str) and ACCOUNT_ID.fullmatch(value) is not None


def _parse_targets(key: str, entries: list[object]) -> tuple[AccountTarget[str], ...]:
    if not entries:
        raise LaunchFailed(f"QA environment {key!r} lists no accounts")
    targets: list[AccountTarget[str]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or set(entry) != {"account", "target"}:
            raise LaunchFailed(f"QA environment {key!r} entry {index} must have exactly account and target")
        account, target = entry["account"], _nonblank(entry["target"])
        if not _valid_account(account):
            raise LaunchFailed(f"QA environment {key!r} entry {index} has an invalid account id")
        if target is None:
            raise LaunchFailed(f"QA environment {key!r} entry {index} needs a non-empty target")
        if any(existing.account == account for existing in targets):
            raise LaunchFailed(f"QA environment {key!r} entry {index} repeats an account")
        targets.append(AccountTarget(account, target))
    return tuple(targets)


def _parse_json(text: str) -> EnvironmentMap:
    try:
        obj = json.loads(text)
    except ValueError:
        raise LaunchFailed("QA environment map is not valid JSON") from None
    if not isinstance(obj, dict):
        raise LaunchFailed("QA environment map must be a JSON object")
    parsed: dict[str, str | tuple[AccountTarget[str], ...]] = {}
    for raw_key, value in obj.items():
        key = _nonblank(raw_key)
        if key is None:
            raise LaunchFailed("QA environment map has an empty environment name")
        if isinstance(value, list):
            parsed[key] = _parse_targets(key, value)
        elif (target := _nonblank(value)) is not None:
            parsed[key] = target
        else:
            raise LaunchFailed(f"QA environment {key!r} must be a non-empty string or a list of accounts")
    return MappingProxyType(parsed)


def parse_environment_map(raw: str) -> EnvironmentMap:
    text = raw.strip()
    if text.startswith(("{", "[")):
        return _parse_json(text)
    parsed: dict[str, str | tuple[AccountTarget[str], ...]] = {}
    for entry in text.split(","):
        key, _, value = entry.partition("=")
        if key.strip():
            parsed[key.strip()] = value.strip()
    return MappingProxyType(parsed)


def pools(environments: EnvironmentMap) -> dict[str, frozenset[str]]:
    return {
        name: frozenset(target.account for target in value)
        for name, value in environments.items()
        if isinstance(value, tuple)
    }


class AccountPool(Generic[T]):
    def __init__(
        self,
        targets: Sequence[AccountTarget[T]],
        account_states: AccountStateReader | None = None,
        project: str | None = None,
    ) -> None:
        if not targets:
            raise LaunchFailed("an account pool needs at least one account")
        if not all(_valid_account(target.account) for target in targets):
            raise LaunchFailed("an account pool has an invalid account id")
        if len({target.account for target in targets}) != len(targets):
            raise LaunchFailed("an account pool names an account twice")
        self._targets = tuple(targets)
        self._account_states = account_states
        self._project = project

    def plan(self) -> AccountPlan[T]:
        accounts = [target.account for target in self._targets]
        read = self._account_states(accounts, self._project) if self._account_states is not None else {}
        states = {account: read.get(account, AccountState()) for account in accounts}
        ranked = sorted(
            (_rank(states[target.account], index), target)
            for index, target in enumerate(self._targets)
            if states[target.account].eligible and states[target.account].admissible
        )
        return AccountPlan(
            tuple(target for _, target in ranked),
            limited=any(state.limited for state in states.values()),
            paced=any(state.paced for state in states.values()),
        )

    def launch(self, attempt: Callable[[AccountTarget[T]], R]) -> R:
        plan = self.plan()
        last_limit: UsageLimit | None = None
        for target in plan.order:
            try:
                return attempt(target)
            except UsageLimit as error:
                last_limit = error
        raise plan.exhausted(last_limit) from last_limit


@dataclass(frozen=True)
class AccountPlan(Generic[T]):
    order: tuple[AccountTarget[T], ...]
    limited: bool
    paced: bool = False

    def exhausted(self, last_limit: UsageLimit | None) -> UsageLimit | LaunchFailed:
        if self.paced and last_limit is None:
            return ForecastFull("no pooled account has room for this job in its usage forecast")
        if self.limited or last_limit is not None:
            return UsageLimit("every pooled account is at its usage limit or unavailable")
        return LaunchFailed("no pooled account is signed in and unpaused")


def _rank(state: AccountState, index: int) -> tuple[float, int, int, tuple[float, int], int]:
    return (-state.score, state.running, state.recent_placements, state.last_placed_at, index)
