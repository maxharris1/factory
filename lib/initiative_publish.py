from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from lib.factory_md import FactoryConfig
from lib.feeder_gates import GateLines, Holds, PathPolicy, Ref, Tracker, Wait, matches_at_or_under
from lib.initiative_graph import DEFAULT_SEARCH_BUDGET, InitiativeGraph, Ticket
from lib.schema import TICKETS

Optimality = Literal["proven-widest", "feasible"]
Risk = Literal["low", "high"]


class PublishError(ValueError):
    pass


class AuthorizationError(PublishError):
    pass


def _require_text(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{name} must be a nonempty stripped string: {value!r}")
    return value


@dataclass(frozen=True)
class PublishAuthorization:
    actor: str
    initiative_id: str
    tracker: Tracker

    def __post_init__(self) -> None:
        _require_text("actor", self.actor)
        _require_text("initiative_id", self.initiative_id)
        if self.tracker not in TICKETS:
            raise ValueError(f"tracker must be one of {TICKETS}: {self.tracker!r}")


@dataclass(frozen=True)
class DraftTicket:
    ticket: Ticket
    risk: Risk = "low"

    def __post_init__(self) -> None:
        if self.risk not in ("low", "high"):
            raise ValueError(f"risk must be low or high: {self.risk!r}")


@dataclass(frozen=True)
class BatchPlan:
    initiative_id: str
    tracker: Tracker
    batch: tuple[str, ...]
    alternatives: tuple[tuple[str, ...], ...]
    optimality: Optimality
    eligible: tuple[str, ...]
    blocked: Mapping[str, Wait]
    held: Mapping[str, Wait]
    protected_review: Mapping[str, tuple[str, ...]]
    explored: int


def _authorized_tracker(
    initiative_id: str,
    drafts: Sequence[DraftTicket],
    configs: Mapping[str, FactoryConfig],
    authorization: PublishAuthorization | None,
) -> Tracker:
    if authorization is None:
        raise AuthorizationError(f"initiative {initiative_id} has no publish authorization")
    if authorization.initiative_id != initiative_id:
        raise AuthorizationError(
            f"authorization is for initiative {authorization.initiative_id}, not {initiative_id}"
        )
    if not drafts:
        raise PublishError(f"initiative {initiative_id} has no draft tickets")
    trackers: dict[str, set[str]] = {}
    for draft in drafts:
        config = configs.get(draft.ticket.repo)
        if config is None:
            raise PublishError(f"{draft.ticket.id}: repo {draft.ticket.repo} has no factory config")
        trackers.setdefault(config.tickets, set()).add(draft.ticket.repo)
    if len(trackers) > 1:
        spread = "; ".join(f"{tracker}: {', '.join(sorted(repos))}" for tracker, repos in sorted(trackers.items()))
        raise AuthorizationError(f"initiative {initiative_id} spans more than one tracker ({spread})")
    (tracker,) = trackers
    if tracker != authorization.tracker:
        raise AuthorizationError(f"authorization is for tracker {authorization.tracker}, drafts publish to {tracker}")
    return authorization.tracker


def _replay_wait(
    batch: tuple[str, ...],
    index: Mapping[str, Ticket],
    tracker: Tracker,
    policies: Mapping[str, PathPolicy],
    done: frozenset[str],
    in_flight: tuple[str, ...],
) -> str | None:
    refs = {tid: Ref(tracker, ticket.repo, tid) for tid, ticket in index.items()}

    def lines(tid: str) -> GateLines:
        ticket = index[tid]
        return GateLines(
            blocked_by=frozenset(refs[dep] for dep in ticket.depends_on),
            touches=frozenset(ticket.touches),
            conflicts_with=frozenset(refs[other] for other in ticket.conflicts_with),
        )

    holds = Holds(policies=policies)
    for tid in in_flight:
        holds.take(refs[tid], (), lines(tid))
    for tid in batch:
        if missing := sorted(set(index[tid].depends_on) - done):
            return f"{tid}: waiting on unfinished dependencies {', '.join(missing)}"
        if (wait := holds.collision(refs[tid], lines(tid))) is not None:
            return f"{tid}: {wait.reason}"
        holds.take(refs[tid], (), lines(tid))
    return None


def _touch_can_reach(hold_paths: tuple[str, ...], touch: str) -> bool:
    wildcard = re.search(r"[*?]", touch)
    if wildcard is None:
        return matches_at_or_under(hold_paths, touch)
    directory = touch[: touch.rfind("/", 0, wildcard.start()) + 1]
    return bool(hold_paths) if not directory else matches_at_or_under(hold_paths, directory)


def _protected_reasons(draft: DraftTicket, config: FactoryConfig) -> tuple[str, ...]:
    reasons = ["Risk: high"] if draft.risk == "high" else []
    hold_paths = config.hold.paths if config.hold else ()
    reasons.extend(f"hold path {touch}" for touch in draft.ticket.touches if _touch_can_reach(hold_paths, touch))
    return tuple(reasons)


def plan_batch(
    initiative_id: str,
    drafts: Sequence[DraftTicket],
    configs: Mapping[str, FactoryConfig],
    *,
    authorization: PublishAuthorization | None,
    done: Iterable[str] = (),
    in_flight: Iterable[str] = (),
    blocked: Iterable[str] = (),
    search_budget: int = DEFAULT_SEARCH_BUDGET,
) -> BatchPlan:
    configs = {repo.strip().lower(): config for repo, config in configs.items()}
    tracker = _authorized_tracker(initiative_id, drafts, configs, authorization)
    repos = {draft.ticket.repo for draft in drafts}
    policies = {
        repo: PathPolicy(
            shared=configs[repo].shared_paths,
            exclusive=configs[repo].exclusive_paths,
            max_holders=configs[repo].max_holders_per_path,
        )
        for repo in repos
    }
    try:
        graph = InitiativeGraph(tuple(draft.ticket for draft in drafts), policies=policies)
    except ValueError as exc:
        raise PublishError(str(exc)) from exc
    report = graph.validate()
    if report.has_errors:
        problems = [f"unknown id: {e.ticket_id} {e.edge_kind} {e.target_id}" for e in report.unknown_ids]
        problems += [f"self edge: {e.ticket_id} {e.edge_kind} {e.target_id}" for e in report.self_edges]
        problems += [f"cycle: {' -> '.join(cycle)}" for cycle in report.cycles]
        raise PublishError(f"initiative {initiative_id} graph is invalid: " + "; ".join(problems))

    done = frozenset(done)
    in_flight = tuple(sorted(set(in_flight)))
    try:
        ready = graph.ready_set(done=done, in_flight=in_flight, blocked=blocked, search_budget=search_budget)
    except ValueError as exc:
        raise PublishError(str(exc)) from exc

    index = {draft.ticket.id: draft.ticket for draft in drafts}
    for candidate in dict.fromkeys((ready.widest, *ready.widest_alternatives)):
        if (wait := _replay_wait(candidate, index, tracker, policies, done, in_flight)) is not None:
            raise PublishError(f"feeder would not admit batch {', '.join(candidate)}: {wait}")

    protected = {
        draft.ticket.id: reasons
        for draft in drafts
        if (reasons := _protected_reasons(draft, configs[draft.ticket.repo]))
    }
    return BatchPlan(
        initiative_id=initiative_id,
        tracker=tracker,
        batch=ready.widest,
        alternatives=ready.widest_alternatives,
        optimality="proven-widest" if ready.optimal else "feasible",
        eligible=ready.eligible,
        blocked=MappingProxyType(dict(ready.blocked)),
        held=MappingProxyType(dict(ready.held)),
        protected_review=MappingProxyType(protected),
        explored=ready.explored,
    )
