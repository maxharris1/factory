from __future__ import annotations

import sys
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, TextIO

from lib.feeder_gates import (
    GateLines,
    Holds,
    PathPolicy,
    Progress,
    Ref,
    RefStatus,
    Wait,
    blocker_waits,
    path_matches,
    paths_collide,
)

EdgeKind = Literal["depends_on", "conflicts_with"]
_MAX_ALTERNATIVES = 32
DEFAULT_SEARCH_BUDGET = 4096


def _require_id(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{name} must be a nonempty stripped string: {value!r}")
    return value


def _normalize_repo(repo: str) -> str:
    if not isinstance(repo, str) or not repo.strip():
        raise ValueError(f"repo must be nonempty: {repo!r}")
    return repo.strip().lower()


def _normalize_path(path: str) -> str:
    if not isinstance(path, str) or not path.strip():
        raise ValueError(f"touch path must be nonempty: {path!r}")
    cleaned = path.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        raise ValueError(f"touch path must be nonempty: {path!r}")
    return cleaned


@dataclass(frozen=True)
class Ticket:
    id: str
    repo: str = "default"
    depends_on: tuple[str, ...] = ()
    touches: tuple[str, ...] = ()
    conflicts_with: tuple[str, ...] = ()
    priority: int | str | None = None

    def __post_init__(self) -> None:
        _require_id("id", self.id)
        object.__setattr__(self, "repo", _normalize_repo(self.repo))
        deps = tuple(_require_id("depends_on", dep) for dep in self.depends_on)
        conflicts = tuple(_require_id("conflicts_with", other) for other in self.conflicts_with)
        touches = tuple(sorted({_normalize_path(path) for path in self.touches}))
        object.__setattr__(self, "depends_on", deps)
        object.__setattr__(self, "conflicts_with", conflicts)
        object.__setattr__(self, "touches", touches)


@dataclass(frozen=True)
class EdgeRef:
    ticket_id: str
    edge_kind: EdgeKind
    target_id: str


@dataclass(frozen=True)
class RedundantEdge:
    ticket_id: str
    edge_kind: EdgeKind
    target_id: str
    via: tuple[str, ...]


@dataclass(frozen=True)
class UnorderedCollision:
    tickets: tuple[str, str]
    reason: str


@dataclass(frozen=True)
class GraphValidation:
    unknown_ids: tuple[EdgeRef, ...] = ()
    self_edges: tuple[EdgeRef, ...] = ()
    cycles: tuple[tuple[str, ...], ...] = ()
    redundant_edges: tuple[RedundantEdge, ...] = ()
    unordered_collisions: tuple[UnorderedCollision, ...] = ()

    @property
    def has_errors(self) -> bool:
        return bool(self.unknown_ids or self.self_edges or self.cycles)

    @property
    def is_valid(self) -> bool:
        return not self.has_errors


@dataclass(frozen=True)
class ReadySet:
    """When optimal is false, widest and its alternatives are the best safe batches found.

    explored counts branching decisions across components. A component with no
    completed batch at the limit gets one greedy pass outside the search budget.
    """

    eligible: tuple[str, ...]
    widest: tuple[str, ...]
    widest_alternatives: tuple[tuple[str, ...], ...]
    blocked: dict[str, Wait]
    held: dict[str, Wait]
    optimal: bool
    explored: int


@dataclass
class _SearchBudget:
    limit: int
    explored: int = 0
    exhausted: bool = False

    def visit(self) -> bool:
        if self.explored >= self.limit:
            self.exhausted = True
            return False
        self.explored += 1
        return True


def _sccs(edges: Mapping[str, tuple[str, ...]]) -> list[tuple[str, ...]]:
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[tuple[str, ...]] = []
    counter = 0

    def visit(node: str) -> None:
        nonlocal counter
        index[node] = low[node] = counter
        counter += 1
        stack.append(node)
        on_stack.add(node)
        for target in edges.get(node, ()):
            if target not in index:
                visit(target)
                low[node] = min(low[node], low[target])
            elif target in on_stack:
                low[node] = min(low[node], index[target])
        if low[node] == index[node]:
            component: list[str] = []
            while True:
                item = stack.pop()
                on_stack.discard(item)
                component.append(item)
                if item == node:
                    break
            if len(component) > 1:
                components.append(tuple(sorted(component)))

    for node in sorted(edges):
        if node not in index:
            visit(node)
    return sorted(components)


def _shortest_path(
    start: str,
    target: str,
    edges: Mapping[str, tuple[str, ...]],
    *,
    skip_direct: bool = False,
) -> tuple[str, ...] | None:
    previous: dict[str, str] = {}
    queue: deque[str] = deque()
    for first in edges.get(start, ()):
        if skip_direct and first == target:
            continue
        if first == target:
            return (start, target)
        if first not in previous:
            previous[first] = start
            queue.append(first)
    while queue:
        node = queue.popleft()
        for nxt in edges.get(node, ()):
            if nxt == target:
                path = [target, node]
                while path[-1] != start:
                    path.append(previous[path[-1]])
                return tuple(reversed(path))
            if nxt != start and nxt not in previous:
                previous[nxt] = node
                queue.append(nxt)
    return None


def _reachable(start: str, edges: Mapping[str, tuple[str, ...]]) -> set[str]:
    seen: set[str] = set()
    queue: deque[str] = deque(edges.get(start, ()))
    while queue:
        node = queue.popleft()
        if node in seen:
            continue
        seen.add(node)
        queue.extend(edges.get(node, ()))
    return seen


@dataclass(frozen=True)
class InitiativeGraph:
    tickets: tuple[Ticket, ...]
    policies: Mapping[str, PathPolicy] = field(default_factory=dict)

    def __post_init__(self) -> None:
        tickets = tuple(self.tickets)
        seen: set[str] = set()
        for ticket in tickets:
            if ticket.id in seen:
                raise ValueError(f"duplicate ticket id {ticket.id}")
            seen.add(ticket.id)
        normalized_policies = {_normalize_repo(repo): policy for repo, policy in self.policies.items()}
        object.__setattr__(self, "tickets", tickets)
        object.__setattr__(self, "policies", MappingProxyType(normalized_policies))

    def _index(self) -> dict[str, Ticket]:
        return {ticket.id: ticket for ticket in self.tickets}

    def _refs(self) -> dict[str, Ref]:
        return {ticket.id: Ref("linear", ticket.repo, ticket.id) for ticket in self.tickets}

    def _gate_lines(self, refs: Mapping[str, Ref]) -> tuple[dict[str, GateLines], dict[str, Ref]]:
        missing_refs: dict[str, Ref] = {}
        lines: dict[str, GateLines] = {}
        for ticket in self.tickets:
            blocked_by: set[Ref] = set()
            for dep in ticket.depends_on:
                if dep in refs:
                    blocked_by.add(refs[dep])
                else:
                    missing = missing_refs.setdefault(dep, Ref("linear", ticket.repo, dep))
                    blocked_by.add(missing)
            conflicts = frozenset(
                refs[other] for other in ticket.conflicts_with if other in refs and other != ticket.id
            )
            lines[ticket.id] = GateLines(
                blocked_by=frozenset(blocked_by),
                touches=frozenset(ticket.touches),
                conflicts_with=conflicts,
            )
        return lines, missing_refs

    def _valid_dep_edges(self, index: Mapping[str, Ticket]) -> dict[str, tuple[str, ...]]:
        return {
            ticket.id: tuple(sorted({dep for dep in ticket.depends_on if dep in index and dep != ticket.id}))
            for ticket in self.tickets
        }

    def validate(self) -> GraphValidation:
        index = self._index()
        refs = self._refs()
        lines, _missing = self._gate_lines(refs)
        dep_edges = self._valid_dep_edges(index)

        unknown_ids: list[EdgeRef] = []
        self_edges: list[EdgeRef] = []
        for ticket in sorted(self.tickets, key=lambda item: item.id):
            for kind, targets in (("depends_on", ticket.depends_on), ("conflicts_with", ticket.conflicts_with)):
                seen_targets: set[str] = set()
                for target in targets:
                    if target in seen_targets:
                        continue
                    seen_targets.add(target)
                    if target == ticket.id:
                        self_edges.append(EdgeRef(ticket.id, kind, target))
                    elif target not in index:
                        unknown_ids.append(EdgeRef(ticket.id, kind, target))

        components = _sccs(dep_edges)
        cycles = tuple(_shortest_path(component[0], component[0], dep_edges) or (component[0], component[0]) for component in components)
        cycle_group = {node: idx for idx, component in enumerate(components) for node in component}

        redundant_edges: list[RedundantEdge] = []
        for ticket in sorted(self.tickets, key=lambda item: item.id):
            dep_counts: dict[str, int] = {}
            for dep in ticket.depends_on:
                dep_counts[dep] = dep_counts.get(dep, 0) + 1
            for dep in dep_edges[ticket.id]:
                same_cycle = (
                    ticket.id in cycle_group and cycle_group[ticket.id] == cycle_group.get(dep)
                )
                via = None if same_cycle else _shortest_path(ticket.id, dep, dep_edges, skip_direct=True)
                if via is not None:
                    redundant_edges.append(RedundantEdge(ticket.id, "depends_on", dep, via))
                elif dep_counts.get(dep, 0) > 1:
                    redundant_edges.append(RedundantEdge(ticket.id, "depends_on", dep, (ticket.id, dep)))

            for other in sorted({item for item in ticket.conflicts_with if item in index and item != ticket.id}):
                if ticket.id in cycle_group and cycle_group[ticket.id] == cycle_group.get(other):
                    continue
                via = _shortest_path(ticket.id, other, dep_edges) or _shortest_path(other, ticket.id, dep_edges)
                if via is not None:
                    redundant_edges.append(RedundantEdge(ticket.id, "conflicts_with", other, via))

        ancestors = {tid: _reachable(tid, dep_edges) for tid in index}
        unordered_collisions: list[UnorderedCollision] = []
        ordered_ids = sorted(index)
        for pos, first in enumerate(ordered_ids):
            holds = Holds(policies=self.policies)
            holds.take(refs[first], (), lines[first])
            for second in ordered_ids[pos + 1:]:
                if second in ancestors[first] or first in ancestors[second]:
                    continue
                wait = holds.collision(refs[second], lines[second])
                if wait is not None:
                    unordered_collisions.append(UnorderedCollision((first, second), wait.reason))

        return GraphValidation(
            unknown_ids=tuple(unknown_ids),
            self_edges=tuple(self_edges),
            cycles=cycles,
            redundant_edges=tuple(redundant_edges),
            unordered_collisions=tuple(unordered_collisions),
        )

    def _require_dag(self) -> tuple[dict[str, Ticket], dict[str, tuple[str, ...]]]:
        report = self.validate()
        if report.has_errors:
            problems: list[str] = []
            if report.unknown_ids:
                problems.append(f"unknown IDs ({len(report.unknown_ids)})")
            if report.self_edges:
                problems.append(f"self edges ({len(report.self_edges)})")
            if report.cycles:
                problems.append(f"cycles ({len(report.cycles)})")
            raise ValueError("graph has structural errors: " + ", ".join(problems))
        index = self._index()
        return index, self._valid_dep_edges(index)

    def ready_layers(self) -> tuple[tuple[str, ...], ...]:
        index, dep_edges = self._require_dag()
        if not index:
            return ()
        depths: dict[str, int] = {}

        def depth_of(tid: str) -> int:
            if tid not in depths:
                deps = dep_edges[tid]
                depths[tid] = 0 if not deps else 1 + max(depth_of(dep) for dep in deps)
            return depths[tid]

        by_layer: dict[int, list[str]] = {}
        for tid in sorted(index):
            by_layer.setdefault(depth_of(tid), []).append(tid)
        return tuple(tuple(by_layer[level]) for level in sorted(by_layer))

    def longest_dependency_chain(self) -> tuple[str, ...]:
        index, dep_edges = self._require_dag()
        if not index:
            return ()
        chains: dict[str, tuple[str, ...]] = {}

        def chain_to(tid: str) -> tuple[str, ...]:
            if tid not in chains:
                deps = dep_edges[tid]
                if not deps:
                    chains[tid] = (tid,)
                else:
                    candidates = [(*chain_to(dep), tid) for dep in deps]
                    chains[tid] = min(candidates, key=lambda path: (-len(path), path))
            return chains[tid]

        all_chains = [chain_to(tid) for tid in sorted(index)]
        return min(all_chains, key=lambda path: (-len(path), path))

    def _may_interact(self, first: Ticket, second: Ticket) -> bool:
        if second.id in first.conflicts_with or first.id in second.conflicts_with:
            return True
        if first.repo != second.repo:
            return False
        policy = self.policies.get(first.repo, PathPolicy())
        for path in first.touches:
            if path_matches(policy.shared, path):
                continue
            for other in second.touches:
                if not path_matches(policy.shared, other) and paths_collide(path, other):
                    return True
        return False

    def _conflict_components(
        self,
        eligible: tuple[str, ...],
        index: Mapping[str, Ticket],
        in_flight: Iterable[str] = (),
    ) -> list[tuple[str, ...]]:
        adjacency: dict[str, list[str]] = {tid: [] for tid in eligible}
        for pos, first in enumerate(eligible):
            for second in eligible[pos + 1:]:
                if self._may_interact(index[first], index[second]):
                    adjacency[first].append(second)
                    adjacency[second].append(first)

        held_paths_by_repo: dict[str, set[str]] = {}
        for tid in in_flight:
            holder = index[tid]
            policy = self.policies.get(holder.repo, PathPolicy())
            if policy.max_holders <= 1:
                continue
            for path in holder.touches:
                if not path_matches(policy.shared, path):
                    held_paths_by_repo.setdefault(holder.repo, set()).add(path)

        for repo, held_paths in held_paths_by_repo.items():
            policy = self.policies.get(repo, PathPolicy())
            repo_eligible = [
                (tid, tuple(path for path in index[tid].touches if not path_matches(policy.shared, path)))
                for tid in eligible
                if index[tid].repo == repo
            ]
            for held_path in held_paths:
                contenders = [
                    tid
                    for tid, touches in repo_eligible
                    if any(paths_collide(touch, held_path) for touch in touches)
                ]
                if len(contenders) > 1:
                    anchor = contenders[0]
                    for other in contenders[1:]:
                        adjacency[anchor].append(other)
                        adjacency[other].append(anchor)

        seen: set[str] = set()
        components: list[tuple[str, ...]] = []
        for tid in eligible:
            if tid in seen:
                continue
            comp: list[str] = []
            queue: deque[str] = deque([tid])
            seen.add(tid)
            while queue:
                node = queue.popleft()
                comp.append(node)
                for neighbor in adjacency[node]:
                    if neighbor not in seen:
                        seen.add(neighbor)
                        queue.append(neighbor)
            components.append(tuple(sorted(comp)))
        return components

    def _widest_component_sets(
        self,
        component: tuple[str, ...],
        base_holds: Holds,
        refs: Mapping[str, Ref],
        lines: Mapping[str, GateLines],
        budget: _SearchBudget,
    ) -> list[tuple[str, ...]]:
        if len(component) == 1:
            return [component]
        best_size = 0
        best_sets: list[tuple[str, ...]] = []
        pending: list[tuple[int, tuple[str, ...], Holds]] = [(0, (), base_holds)]
        while pending:
            pos, chosen, holds = pending.pop()
            needed = best_size + 1 if len(best_sets) >= _MAX_ALTERNATIVES else best_size
            if len(chosen) + len(component) - pos < needed:
                continue
            if pos == len(component):
                if len(chosen) > best_size:
                    best_size = len(chosen)
                    best_sets.clear()
                best_sets.append(chosen)
                continue
            if not budget.visit():
                break
            tid = component[pos]
            pending.append((pos + 1, chosen, holds))
            if holds.collision(refs[tid], lines[tid]) is None:
                trial = Holds(held=holds.held.copy(), policies=self.policies)
                trial.take(refs[tid], (), lines[tid])
                pending.append((pos + 1, (*chosen, tid), trial))

        if best_sets:
            return best_sets
        greedy = Holds(held=base_holds.held.copy(), policies=self.policies)
        batch = []
        for tid in component:
            if greedy.collision(refs[tid], lines[tid]) is None:
                greedy.take(refs[tid], (), lines[tid])
                batch.append(tid)
        return [tuple(batch)]

    def ready_set(
        self,
        *,
        done: Iterable[str] = (),
        in_flight: Iterable[str] = (),
        blocked: Iterable[str] = (),
        search_budget: int = DEFAULT_SEARCH_BUDGET,
    ) -> ReadySet:
        if not isinstance(search_budget, int) or search_budget < 0:
            raise ValueError("search_budget must be a nonnegative integer")
        budget = _SearchBudget(search_budget)
        index = self._index()
        done_set = set(done)
        in_flight_set = set(in_flight)
        blocked_set = set(blocked)
        for label, group in (("done", done_set), ("in_flight", in_flight_set), ("blocked", blocked_set)):
            if unknown := group - index.keys():
                raise ValueError(f"unknown ticket IDs in {label}: {sorted(unknown)}")
        if overlap := (done_set & in_flight_set) | (done_set & blocked_set) | (in_flight_set & blocked_set):
            raise ValueError(f"tickets cannot be in multiple states: {sorted(overlap)}")

        refs = self._refs()
        lines, missing_refs = self._gate_lines(refs)
        gated = {refs[tid]: lines[tid] for tid in index}
        statuses: dict[Ref, RefStatus] = {}
        for tid, ref in refs.items():
            if tid in done_set:
                statuses[ref] = RefStatus(Progress.DONE)
            elif tid in blocked_set:
                statuses[ref] = RefStatus(Progress.UNFINISHED, detail="blocked")
            else:
                statuses[ref] = RefStatus(Progress.OPEN)
        for missing_ref in missing_refs.values():
            statuses[missing_ref] = RefStatus(Progress.MISSING)

        dep_waits = blocker_waits(gated, statuses)
        holds = Holds(policies=self.policies)
        for tid in sorted(in_flight_set):
            holds.take(refs[tid], (), lines[tid])

        blocked_waits: dict[str, Wait] = {}
        held_waits: dict[str, Wait] = {}
        eligible_list: list[str] = []
        inactive = done_set | in_flight_set | blocked_set
        for tid in sorted(index):
            if tid in inactive:
                continue
            ref = refs[tid]
            if ref in dep_waits:
                blocked_waits[tid] = dep_waits[ref]
            elif (wait := holds.collision(ref, lines[tid])) is not None:
                held_waits[tid] = wait
            else:
                eligible_list.append(tid)

        eligible = tuple(eligible_list)
        alternatives: list[tuple[str, ...]] = [()]
        for component in self._conflict_components(eligible, index, in_flight_set):
            comp_sets = self._widest_component_sets(component, holds, refs, lines, budget)
            alternatives = sorted(
                tuple(sorted((*prefix, *choice))) for prefix in alternatives for choice in comp_sets
            )[:_MAX_ALTERNATIVES]

        return ReadySet(
            eligible=eligible,
            widest=alternatives[0],
            widest_alternatives=tuple(alternatives),
            blocked=blocked_waits,
            held=held_waits,
            optimal=not budget.exhausted,
            explored=budget.explored,
        )

    def format_plan(
        self,
        *,
        done: Iterable[str] = (),
        in_flight: Iterable[str] = (),
        blocked: Iterable[str] = (),
        search_budget: int = DEFAULT_SEARCH_BUDGET,
    ) -> str:
        report = self.validate()
        ready = self.ready_set(done=done, in_flight=in_flight, blocked=blocked, search_budget=search_budget)
        lines: list[str] = []

        deps = [
            f"  {ticket.id} -> {', '.join(ticket.depends_on)}"
            for ticket in sorted(self.tickets, key=lambda item: item.id)
            if ticket.depends_on
        ]
        lines.append("Direct dependencies:")
        lines.extend(deps or ["  (none)"])

        lines.append("Transient conflicts:")
        if report.unordered_collisions:
            lines.extend(
                f"  {item.tickets[0]} <-> {item.tickets[1]} ({item.reason})"
                for item in report.unordered_collisions
            )
        else:
            lines.append("  (none)")

        if report.has_errors:
            lines.append("Validation errors:")
            for item in report.unknown_ids:
                lines.append(f"  unknown-id: {item.ticket_id} {item.edge_kind} {item.target_id}")
            for item in report.self_edges:
                lines.append(f"  self-edge: {item.ticket_id} {item.edge_kind} {item.target_id}")
            for cycle in report.cycles:
                lines.append(f"  cycle: {' -> '.join(cycle)}")
            lines.append("Longest dependency chain: unavailable (graph has structural errors)")
            lines.append("Ready layers: unavailable (graph has structural errors)")
        else:
            if report.redundant_edges:
                lines.append("Redundant edges:")
                for item in report.redundant_edges:
                    lines.append(
                        f"  {item.ticket_id} {item.edge_kind} {item.target_id} (via {' -> '.join(item.via)})"
                    )
            chain = self.longest_dependency_chain()
            if chain:
                lines.append(f"Longest dependency chain ({len(chain)}): {' -> '.join(chain)}")
            else:
                lines.append("Longest dependency chain (0): (none)")
            layers = self.ready_layers()
            lines.append("Ready layers:")
            if layers:
                lines.extend(f"  Layer {idx}: {', '.join(layer)}" for idx, layer in enumerate(layers))
            else:
                lines.append("  (none)")

        lines.append(f"Eligible: {', '.join(ready.eligible) if ready.eligible else '(none)'}")
        label = "Widest safe ready set" if ready.optimal else "Safe ready set (optimality not proved)"
        lines.append(f"{label}: {', '.join(ready.widest) if ready.widest else '(none)'}")
        if ready.held:
            lines.append("Held by in-flight conflicts:")
            lines.extend(f"  {tid}: {wait.reason}" for tid, wait in sorted(ready.held.items()))
        if ready.blocked:
            lines.append("Blocked by dependencies:")
            lines.extend(f"  {tid}: {wait.reason}" for tid, wait in sorted(ready.blocked.items()))
        return "\n".join(lines)


def print_plan(
    graph: InitiativeGraph,
    *,
    file: TextIO | None = None,
    done: Iterable[str] = (),
    in_flight: Iterable[str] = (),
    blocked: Iterable[str] = (),
    search_budget: int = DEFAULT_SEARCH_BUDGET,
) -> str:
    rendered = graph.format_plan(done=done, in_flight=in_flight, blocked=blocked, search_budget=search_budget)
    print(rendered, file=sys.stdout if file is None else file)
    return rendered
