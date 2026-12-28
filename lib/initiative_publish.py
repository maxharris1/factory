from __future__ import annotations

import heapq
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Literal, Protocol, cast

from lib.factory_md import FactoryConfig
from lib.feeder.template import parse_intake
from lib.feeder_gates import (
    _GATE_LINE,
    GateLines,
    Holds,
    PathPolicy,
    Progress,
    Ref,
    Tracker,
    Wait,
    github_ref,
    github_refs,
    linear_status,
    matches_at_or_under,
    parse_gate_lines,
    visible_gate_entries,
)
from lib.initiative_graph import DEFAULT_SEARCH_BUDGET, InitiativeGraph, Ticket
from lib.orch_yml import DEFAULT_INTAKE_LABEL
from lib.schema import TICKETS
from lib.ticket_check import _match_header, _split_gate_entries, preview_ticket

Optimality = Literal["proven-widest", "feasible"]
Risk = Literal["low", "high"]
MANIFEST_VERSION = 1


class PublishError(ValueError):
    pass


class AuthorizationError(PublishError):
    pass


class AmbiguousCreateError(PublishError):
    pass


class TrackerPermissionError(PublishError):
    pass


class PublishHalted(PublishError):
    def __init__(self, message: str, manifest: PublishManifest) -> None:
        super().__init__(message)
        self.manifest = manifest


class ReadbackMismatchError(PublishHalted):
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


_PROGRAM_KEY_MARKER = re.compile(r"^<!-- factory-program-key: (?P<key>\S+) -->$")


def program_key(initiative_id: str, ticket_id: str) -> str:
    for name, part in (("initiative_id", initiative_id), ("ticket_id", ticket_id)):
        _require_text(name, part)
        if re.search(r"\s|-->", part):
            raise ValueError(f"{name} cannot hold whitespace or -->: {part!r}")
    return f"{initiative_id}:{ticket_id}"


def program_key_marker(key: str) -> str:
    return f"<!-- factory-program-key: {key} -->"


def extract_program_key(body: str) -> str | None:
    keys = [match.group("key") for line in body.splitlines() if (match := _PROGRAM_KEY_MARKER.match(line.strip()))]
    if len(keys) > 1:
        raise PublishError(f"body has {len(keys)} program key markers: {', '.join(keys)}")
    return keys[0] if keys else None


@dataclass(frozen=True)
class DraftTicket:
    ticket: Ticket
    risk: Risk = "low"
    title: str = ""
    body: str = ""
    labels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.risk not in ("low", "high"):
            raise ValueError(f"risk must be low or high: {self.risk!r}")
        object.__setattr__(self, "labels", tuple(_require_text("label", label) for label in self.labels))


@dataclass(frozen=True)
class StoredTicket:
    repo: str
    external_id: str
    title: str
    body: str
    labels: tuple[str, ...] = ()
    state: str = "open"
    active: bool = False
    linear_blocked_by: tuple[tuple[str, str | None], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "repo", self.repo.strip().lower())
        _require_text("external_id", self.external_id)


@dataclass(frozen=True)
class ManifestEntry:
    ticket_id: str
    repo: str
    program_key: str
    external_id: str | None = None
    dependencies: tuple[Ref, ...] = ()
    conflicts: tuple[Ref, ...] = ()
    readback_verified: bool = False
    activated: bool = False
    protected_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class PublishManifest:
    initiative_id: str
    tracker: Tracker
    plan: BatchPlan
    entries: Mapping[str, ManifestEntry]
    activated: tuple[str, ...] = ()
    halted: bool = False
    halt_reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        plan = self.plan
        return {
            "version": MANIFEST_VERSION,
            "initiative_id": self.initiative_id,
            "tracker": self.tracker,
            "plan": {
                "initiative_id": plan.initiative_id,
                "tracker": plan.tracker,
                "batch": list(plan.batch),
                "alternatives": [list(batch) for batch in plan.alternatives],
                "optimality": plan.optimality,
                "eligible": list(plan.eligible),
                "blocked": {tid: _wait_dict(wait) for tid, wait in plan.blocked.items()},
                "held": {tid: _wait_dict(wait) for tid, wait in plan.held.items()},
                "protected_review": {tid: list(reasons) for tid, reasons in plan.protected_review.items()},
                "explored": plan.explored,
            },
            "entries": {
                tid: {
                    "ticket_id": entry.ticket_id,
                    "repo": entry.repo,
                    "program_key": entry.program_key,
                    "external_id": entry.external_id,
                    "dependencies": [_ref_list_dict(ref) for ref in entry.dependencies],
                    "conflicts": [_ref_list_dict(ref) for ref in entry.conflicts],
                    "readback_verified": entry.readback_verified,
                    "activated": entry.activated,
                    "protected_reasons": list(entry.protected_reasons),
                }
                for tid, entry in self.entries.items()
            },
            "activated": list(self.activated),
            "halted": self.halted,
            "halt_reason": self.halt_reason,
        }

    @classmethod
    def from_dict(cls, data: object) -> PublishManifest:
        """Rebuild a manifest `to_dict` wrote, refusing any shape it would not have written."""
        top = _fields(data, _MANIFEST_KEYS, "manifest")
        version = top["version"]
        if type(version) is not int or version != MANIFEST_VERSION:
            raise PublishError(f"manifest version must be {MANIFEST_VERSION}: {version!r}")
        initiative_id = _text(top["initiative_id"], "initiative_id")
        tracker = _tracker(top["tracker"], "tracker")
        plan = _plan_from(top["plan"], initiative_id, tracker)
        raw_entries = top["entries"]
        if not isinstance(raw_entries, Mapping):
            raise PublishError("entries must be an object")
        entries = {tid: _entry_from(raw, tid, initiative_id, tracker) for tid, raw in raw_entries.items()}
        activated = _texts(top["activated"], "activated")
        if len(set(activated)) != len(activated):
            raise PublishError(f"activated repeats a ticket: {list(activated)}")
        if set(activated) != {tid for tid, entry in entries.items() if entry.activated}:
            raise PublishError(f"activated {list(activated)} disagrees with the entries marked activated")
        halted = _flag(top["halted"], "halted")
        halt_reason = _optional_text(top["halt_reason"], "halt_reason")
        if halted != (halt_reason is not None):
            raise PublishError(f"halted={halted} needs {'a' if halted else 'no'} halt_reason")
        return cls(initiative_id, tracker, plan, MappingProxyType(entries), activated, halted, halt_reason)


class _TicketWriter(Protocol):
    def check_permissions(self, repo: str) -> None:
        """Raise `TrackerPermissionError` unless this client can create, edit and activate tickets in `repo`
        (and, on Linear, add blocks relations to them)."""
        ...

    def find_by_program_key(self, repo: str, program_key: str) -> Sequence[StoredTicket]:
        """Return existing tickets in `repo` carrying `program_key`.

        Tracker search indexes can lag a create; `stage_publish` halts fail-closed on
        duplicates if a lagging lookup leads to a second create.
        """
        ...

    def create_ticket(
        self, repo: str, *, title: str, body: str, labels: Sequence[str] = (), program_key: str
    ) -> StoredTicket: ...

    def update_ticket(self, repo: str, external_id: str, *, body: str) -> StoredTicket: ...

    def read_ticket(self, repo: str, external_id: str) -> StoredTicket: ...


class TrackerClient(_TicketWriter, Protocol):
    def activate_ticket(self, repo: str, external_id: str, *, label: str) -> StoredTicket: ...


class LinearTrackerClient(_TicketWriter, Protocol):
    """`create_ticket` must leave the ticket outside the intake state; only `activate_ticket` moves it in."""

    def add_linear_blocker(self, repo: str, external_id: str, *, blocker_id: str) -> StoredTicket: ...

    def activate_ticket(self, repo: str, external_id: str, *, state: str) -> StoredTicket: ...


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


_MANIFEST_KEYS = ("version", "initiative_id", "tracker", "plan", "entries", "activated", "halted", "halt_reason")
_PLAN_KEYS = (
    "initiative_id",
    "tracker",
    "batch",
    "alternatives",
    "optimality",
    "eligible",
    "blocked",
    "held",
    "protected_review",
    "explored",
)
_ENTRY_KEYS = (
    "ticket_id",
    "repo",
    "program_key",
    "external_id",
    "dependencies",
    "conflicts",
    "readback_verified",
    "activated",
    "protected_reasons",
)
_WAIT_KEYS = ("reason", "attention", "open_blockers")


def _ref_list_dict(ref: Ref) -> list[str]:
    return [ref.tracker, ref.repo, ref.key]


def _wait_dict(wait: Wait) -> dict[str, object]:
    return {
        "reason": wait.reason,
        "attention": wait.attention,
        "open_blockers": [_ref_list_dict(ref) for ref in wait.open_blockers],
    }


def _fields(data: object, keys: tuple[str, ...], where: str) -> Mapping[str, object]:
    if not isinstance(data, Mapping):
        raise PublishError(f"{where} must be an object: {data!r}")
    if missing := [key for key in keys if key not in data]:
        raise PublishError(f"{where} is missing {', '.join(missing)}")
    if unknown := sorted(map(str, set(data) - set(keys))):
        raise PublishError(f"{where} has unknown keys {', '.join(unknown)}")
    return data


def _optional_text(value: object, where: str) -> str | None:
    return None if value is None else _text(value, where)


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise PublishError(f"{where} must be a nonempty stripped string: {value!r}")
    return value


def _flag(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise PublishError(f"{where} must be true or false: {value!r}")
    return value


def _items(value: object, where: str) -> list[object]:
    if not isinstance(value, list):
        raise PublishError(f"{where} must be a list: {value!r}")
    return value


def _texts(value: object, where: str) -> tuple[str, ...]:
    return tuple(_text(item, f"{where}[{n}]") for n, item in enumerate(_items(value, where)))


def _tracker(value: object, where: str) -> Tracker:
    if value not in TICKETS:
        raise PublishError(f"{where} must be one of {TICKETS}: {value!r}")
    return cast(Tracker, value)


def _refs_from(value: object, where: str, trackers: tuple[str, ...]) -> tuple[Ref, ...]:
    refs = []
    for n, item in enumerate(_items(value, where)):
        if not isinstance(item, list) or len(item) != 3:
            raise PublishError(f"{where}[{n}] must be [tracker, repo, key]: {item!r}")
        tracker = _tracker(item[0], f"{where}[{n}] tracker")
        if tracker not in trackers:
            raise PublishError(f"{where}[{n}] is a {tracker} ref in a {trackers[0]} manifest")
        refs.append(Ref(tracker, _text(item[1], f"{where}[{n}] repo"), _text(item[2], f"{where}[{n}] key")))
    return tuple(refs)


def _keyed_by_ticket(value: object, where: str, parse: Callable[[object, str], object]) -> MappingProxyType:
    if not isinstance(value, Mapping):
        raise PublishError(f"{where} must be an object: {value!r}")
    return MappingProxyType({_text(tid, f"{where} key"): parse(raw, f"{where}[{tid}]") for tid, raw in value.items()})


def _wait_from(value: object, where: str) -> Wait:
    raw = _fields(value, _WAIT_KEYS, where)
    return Wait(
        _text(raw["reason"], f"{where}.reason"),
        _optional_text(raw["attention"], f"{where}.attention"),
        _refs_from(raw["open_blockers"], f"{where}.open_blockers", TICKETS),
    )


def _plan_from(value: object, initiative_id: str, tracker: Tracker) -> BatchPlan:
    raw = _fields(value, _PLAN_KEYS, "plan")
    if raw["initiative_id"] != initiative_id:
        raise PublishError(f"plan.initiative_id {raw['initiative_id']!r} is not {initiative_id!r}")
    if raw["tracker"] != tracker:
        raise PublishError(f"plan.tracker {raw['tracker']!r} is not {tracker!r}")
    if raw["optimality"] not in ("proven-widest", "feasible"):
        raise PublishError(f"plan.optimality must be proven-widest or feasible: {raw['optimality']!r}")
    explored = raw["explored"]
    if type(explored) is not int or explored < 0:
        raise PublishError(f"plan.explored must be a non-negative integer: {explored!r}")
    alternatives = _items(raw["alternatives"], "plan.alternatives")
    return BatchPlan(
        initiative_id=initiative_id,
        tracker=tracker,
        batch=_texts(raw["batch"], "plan.batch"),
        alternatives=tuple(_texts(batch, f"plan.alternatives[{n}]") for n, batch in enumerate(alternatives)),
        optimality=cast(Optimality, raw["optimality"]),
        eligible=_texts(raw["eligible"], "plan.eligible"),
        blocked=_keyed_by_ticket(raw["blocked"], "plan.blocked", _wait_from),
        held=_keyed_by_ticket(raw["held"], "plan.held", _wait_from),
        protected_review=_keyed_by_ticket(raw["protected_review"], "plan.protected_review", _texts),
        explored=explored,
    )


def _entry_from(value: object, tid: object, initiative_id: str, tracker: Tracker) -> ManifestEntry:
    where = f"entries[{tid}]"
    raw = _fields(value, _ENTRY_KEYS, where)
    if raw["ticket_id"] != tid:
        raise PublishError(f"{where}.ticket_id is {raw['ticket_id']!r}")
    ticket_id = _text(tid, f"{where}.ticket_id")
    key = _text(raw["program_key"], f"{where}.program_key")
    try:
        expected = program_key(initiative_id, ticket_id)
    except ValueError as exc:
        raise PublishError(f"{where}: {exc}") from exc
    if key != expected:
        raise PublishError(f"{where}.program_key {key} is not {expected}")
    return ManifestEntry(
        ticket_id,
        _text(raw["repo"], f"{where}.repo"),
        key,
        external_id=_optional_text(raw["external_id"], f"{where}.external_id"),
        dependencies=_refs_from(raw["dependencies"], f"{where}.dependencies", (tracker,)),
        conflicts=_refs_from(raw["conflicts"], f"{where}.conflicts", (tracker,)),
        readback_verified=_flag(raw["readback_verified"], f"{where}.readback_verified"),
        activated=_flag(raw["activated"], f"{where}.activated"),
        protected_reasons=_texts(raw["protected_reasons"], f"{where}.protected_reasons"),
    )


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


_GATE_HEADERS = {
    "Depends on": "depends on",
    "Blocked by": "depends on",
    "Conflicts with": "conflicts with",
    "Touches": "touches",
}


def _lines(body: str) -> list[str]:
    return re.sub(r"\r\n?", "\n", body).split("\n")


def _top_level_gate_lines(lines: Sequence[str]) -> Iterable[tuple[int, re.Match[str], str]]:
    """Raw gate lines the feeder reads, each with the comment text after its header that must stay hidden."""
    seen: set[int] = set()
    for index, visible, hidden in visible_gate_entries("\n".join(lines)):
        if index is None or index in seen or index >= len(lines):
            continue
        raw = lines[index]
        match = _GATE_LINE.match(raw)
        if match is None or _match_header(raw) is None or _GATE_LINE.match(visible) is None:
            continue
        if any(column < match.start("rest") for column in hidden):
            continue
        seen.add(index)
        yield index, match, "".join(raw[column] for column in hidden)


def _gate_headers(lines: Iterable[str]) -> Iterator[tuple[str, str]]:
    for line in lines:
        if (header := _match_header(line)) is not None and (kind := _GATE_HEADERS.get(header[0])):
            yield kind, header[2]


_LINEAR_ID = re.compile(r"^[A-Z][A-Z0-9]*-[1-9][0-9]*$")
_LINEAR_CLOSED = frozenset({"completed", "canceled", "cancelled", "closed", "done"})


def _resolved(token: str, repo: str, linear_drafts: frozenset[str] | None) -> bool:
    if linear_drafts is None:
        return bool(github_refs(token, repo))
    # Draft ids such as P09-1 look like Linear keys but are not tracker ids yet.
    return _LINEAR_ID.fullmatch(token) is not None and token not in linear_drafts


def _tokens(value: str) -> Iterator[str]:
    tokens = (raw.strip("*_") for entry in _split_gate_entries(value) for raw in entry.split())
    return (token for token in tokens if token and token.lower() != "none")


def _unresolved(value: str, repo: str, linear_drafts: frozenset[str] | None) -> list[str]:
    return [token for token in _tokens(value) if not _resolved(token, repo, linear_drafts)]


def _gate_values(body: str) -> Iterator[tuple[str, str]]:
    visible = (text for _index, text, _hidden in visible_gate_entries(body))
    return ((kind, value) for kind, value in _gate_headers(visible) if kind != "touches")


def _unresolved_gates(body: str, repo: str, linear_drafts: frozenset[str] | None) -> list[str]:
    return [token for _, value in _gate_values(body) for token in _unresolved(value, repo, linear_drafts)]


def _linear_keys(body: str, linear_drafts: frozenset[str]) -> dict[str, set[str]]:
    named: dict[str, set[str]] = {"depends on": set(), "conflicts with": set()}
    for kind, value in _gate_values(body):
        named[kind].update(token for token in _tokens(value) if _resolved(token, "", linear_drafts))
    return named


def _gate_kind(match: re.Match[str]) -> str:
    kind = " ".join(match.group("kind").lower().split())
    return "depends on" if kind == "blocked by" else kind


def _ref_list(refs: Iterable[Ref], home: str) -> str:
    return ", ".join(ref.label(home) for ref in sorted(refs, key=Ref.sort_key)) or "none"


def substitute_github_refs(
    body: str,
    repo: str,
    *,
    dependencies: Iterable[Ref],
    conflicts: Iterable[Ref],
    touches: Iterable[str],
    key: str,
    comments: bool = True,
) -> str:
    """`comments=False` drops the comment after each gate line it rewrites or removes, as earlier publishes did."""
    values = {"depends on": _ref_list(dependencies, repo), "conflicts with": _ref_list(conflicts, repo)}
    lines = _lines(body)
    seen: set[str] = set()
    dropped: set[int] = set()
    for index, match, comment in _top_level_gate_lines(lines):
        kind = _gate_kind(match)
        comment = comment if comments else ""
        if kind not in values:
            seen.add(kind)
        elif kind in seen and comment:
            lines[index] = comment
        elif kind in seen:
            dropped.add(index)
        else:
            seen.add(kind)
            line = match.string
            separator = re.match(r"[\s:*_]*", match.group("rest")).group(0)
            lines[index] = (
                line[: match.start("kind")]
                + kind.capitalize()
                + line[match.end("kind") : match.start("rest")]
                + (separator if ":" in separator else ": ")
                + values[kind]
                + (" " + comment if comment else "")
            )
    kept = [line for index, line in enumerate(lines) if index not in dropped]
    missing = ["Depends on: " + values["depends on"]] if "depends on" not in seen else []
    if "conflicts with" not in seen and values["conflicts with"] != "none":
        missing.append("Conflicts with: " + values["conflicts with"])
    touches = sorted(touches)
    if "touches" not in seen and touches:
        missing.append("Touches: " + ", ".join(touches))
    if extract_program_key(body) is None:
        missing.extend(("", program_key_marker(key)))
    text = "\n".join(kept).rstrip("\n")
    return text + ("\n\n" + "\n".join(missing) if missing else "") + "\n"


def _gate_form(body: str, repo: str) -> tuple[str, GateLines, dict[str, frozenset[str]]]:
    """A body's text without its gate lines, the gates the feeder reads, and the gate ids that are not refs.

    Earlier publishes appended a gate line instead of rewriting one inside HTML.
    """
    lines = _lines(body)
    dropped: set[int] = set()
    for index, _match, comment in _top_level_gate_lines(lines):
        if comment:
            lines[index] = comment
        else:
            dropped.add(index)
    text = "\n".join(line for index, line in enumerate(lines) if index not in dropped)
    others: dict[str, set[str]] = {}
    for kind, value in _gate_values(body):
        others.setdefault(kind, set()).update(token for token in _tokens(value) if not github_refs(token, repo))
    return text, parse_gate_lines(body, repo), {kind: frozenset(ids) for kind, ids in others.items() if ids}


def _matches_activated(
    draft: DraftTicket, dependencies: Iterable[Ref], conflicts: Iterable[Ref], key: str, stored: str
) -> bool:
    repo = draft.ticket.repo
    form = _gate_form(stored, repo)
    bodies = (_resolved_body(draft, dependencies, conflicts, key, comments=comments) for comments in (True, False))
    return any(form == _gate_form(body, repo) for body in bodies)


def _topological(drafts: Sequence[DraftTicket]) -> list[DraftTicket]:
    by_id = {draft.ticket.id: draft for draft in drafts}
    waiting = {tid: set(draft.ticket.depends_on) for tid, draft in by_id.items()}
    ready = [tid for tid, deps in waiting.items() if not deps]
    heapq.heapify(ready)
    order: list[DraftTicket] = []
    while ready:
        tid = heapq.heappop(ready)
        order.append(by_id[tid])
        for other, deps in waiting.items():
            if tid in deps:
                deps.discard(tid)
                if not deps:
                    heapq.heappush(ready, other)
    return order


def _has_label(labels: Iterable[str], wanted: str) -> bool:
    return any(label.casefold() == wanted.casefold() for label in labels)


def _gate_refs(
    draft: DraftTicket, refs: Mapping[str, Ref], linear_drafts: frozenset[str] | None
) -> tuple[tuple[Ref, ...], tuple[Ref, ...]]:
    repo = draft.ticket.repo
    if linear_drafts is None:
        external = parse_gate_lines(draft.body, repo)
        blockers, conflicting = external.blocked_by, external.conflicts_with
    else:
        named = _linear_keys(draft.body, linear_drafts)
        blockers = {Ref("linear", repo, key) for key in named["depends on"]}
        conflicting = {Ref("linear", repo, key) for key in named["conflicts with"]}
    dependencies = blockers | {refs[dep] for dep in draft.ticket.depends_on}
    conflicts = conflicting | {refs[other] for other in draft.ticket.conflicts_with}
    return tuple(sorted(dependencies, key=Ref.sort_key)), tuple(sorted(conflicts, key=Ref.sort_key))


def _resolved_body(
    draft: DraftTicket, dependencies: Iterable[Ref], conflicts: Iterable[Ref], key: str, *, comments: bool = True
) -> str:
    return substitute_github_refs(
        draft.body,
        draft.ticket.repo,
        dependencies=dependencies,
        conflicts=conflicts,
        touches=draft.ticket.touches,
        key=key,
        comments=comments,
    )


def _preflight(
    draft: DraftTicket,
    key: str,
    intake_label: str | None,
    provisional: Mapping[str, Ref],
    linear_drafts: frozenset[str] | None,
) -> None:
    tid, repo = draft.ticket.id, draft.ticket.repo
    if not draft.title.strip() or not draft.body.strip():
        raise PublishError(f"{tid}: draft needs a title and a body")
    embedded = extract_program_key(draft.body)
    if embedded not in (None, key):
        raise PublishError(f"{tid}: body carries program key {embedded}, expected {key}")
    if intake_label is not None and _has_label(draft.labels, intake_label):
        raise PublishError(f"{tid}: draft labels carry intake label {intake_label}; activation adds it")
    gates = parse_gate_lines(draft.body, repo)
    if linear_drafts is not None and (github := gates.blocked_by | gates.conflicts_with):
        raise PublishError(
            f"{tid}: Linear draft names GitHub refs {_ref_list(github, repo)}; Linear blockers are native relations"
        )
    if gates.touches and gates.touches != frozenset(draft.ticket.touches):
        raise PublishError(
            f"{tid}: Touches line names {', '.join(sorted(gates.touches))}, "
            f"graph has {', '.join(draft.ticket.touches)}"
        )
    named: dict[str, set[str]] = {}
    for kind, value in _gate_values(draft.body):
        named.setdefault(kind, set()).update(_unresolved(value, repo, linear_drafts))
    for kind, ids in named.items():
        edges = set(draft.ticket.depends_on if kind == "depends on" else draft.ticket.conflicts_with)
        if ids != edges:
            raise PublishError(
                f"{tid}: {kind.capitalize()} line names {', '.join(sorted(ids)) or 'none'}, "
                f"graph has {', '.join(sorted(edges)) or 'none'}"
            )
    if linear_drafts is not None and (external := _linear_keys(draft.body, linear_drafts)["conflicts with"]):
        raise PublishError(
            f"{tid}: Conflicts with line names {', '.join(sorted(external))} outside the initiative; "
            "the feeder does not enforce Linear conflicts"
        )
    resolved = _resolved_body(draft, *_gate_refs(draft, provisional, linear_drafts), key)
    if stray := _unresolved_gates(resolved, repo, linear_drafts):
        raise PublishError(f"{tid}: gate line the publisher cannot rewrite names {', '.join(stray)}")


def _linear_blocker_problem(
    entry: ManifestEntry, stored: StoredTicket, linear_drafts: frozenset[str], created: frozenset[str]
) -> str | None:
    named = _linear_keys(stored.body, linear_drafts)
    expected = {dep.key for dep in entry.dependencies}
    for kind, refs in (("depends on", entry.dependencies), ("conflicts with", entry.conflicts)):
        if named[kind] != {ref.key for ref in refs}:
            return (
                f"stored Linear {kind.capitalize()} line names {', '.join(sorted(named[kind])) or 'none'}, "
                f"manifest has {_ref_list(refs, '')}"
            )
    keys = [key for key, _ in stored.linear_blocked_by]
    if len(set(keys)) != len(keys) or set(keys) != expected or not all(map(_LINEAR_ID.fullmatch, keys)):
        return f"native blockers are {', '.join(keys) or 'none'}, expected {', '.join(sorted(expected)) or 'none'}"
    for key, state_type in stored.linear_blocked_by:
        progress = linear_status(state_type).progress
        if progress is Progress.UNFINISHED or (key in created and progress is not Progress.OPEN):
            return f"native blocker {key} is {state_type}"
    return None


def _readback_problem(
    draft: DraftTicket,
    entry: ManifestEntry,
    stored: StoredTicket,
    config: FactoryConfig,
    intake: str,
    linear_drafts: frozenset[str] | None,
    created: frozenset[str],
) -> str | None:
    repo = draft.ticket.repo
    if (stored.repo, stored.external_id) != (repo, entry.external_id):
        return f"read back {stored.repo}#{stored.external_id}"
    if linear_drafts is None:
        if stored.state != "open" or stored.active or _has_label(stored.labels, intake):
            return f"stored ticket is {stored.state}, active={stored.active} before activation"
    elif (
        stored.active
        or not stored.state.strip()
        or stored.state.casefold() in (intake.casefold(), *_LINEAR_CLOSED)
    ):
        return f"stored ticket is {stored.state!r}, active={stored.active} before activation"
    if missing := [label for label in draft.labels if not _has_label(stored.labels, label)]:
        return f"stored labels dropped {', '.join(missing)}"
    try:
        stored_key = extract_program_key(stored.body)
    except PublishError as exc:
        return str(exc)
    if stored_key != entry.program_key:
        return f"stored program key is {stored_key}, expected {entry.program_key}"
    gates = parse_gate_lines(stored.body, repo)
    if linear_drafts is not None and (github := gates.blocked_by | gates.conflicts_with):
        return f"Linear gate lines name GitHub refs {_ref_list(github, repo)}"
    if stray := _unresolved_gates(stored.body, repo, linear_drafts):
        return f"gate line names unresolved {', '.join(stray)}"
    touches = frozenset(draft.ticket.touches)
    requires = parse_gate_lines(draft.body, repo).requires
    if linear_drafts is None:
        expected = GateLines(frozenset(entry.dependencies), touches, frozenset(entry.conflicts), requires)
        native = expected.blocked_by
    else:
        expected = GateLines(touches=touches, requires=requires)
        native = frozenset(Ref("linear", repo, dep.key) for dep in entry.dependencies)
        if (problem := _linear_blocker_problem(entry, stored, linear_drafts, created)) is not None:
            return problem
    if gates != expected:
        return f"stored gate lines {gates} differ from {expected}"
    preview = preview_ticket(
        stored.body,
        repo=repo,
        title=stored.title,
        labels=stored.labels,
        factory=config,
        linear_blocked_by=stored.linear_blocked_by,
    )
    if not (preview.ok and preview.intake_accepted):
        return "intake would refuse it: " + "; ".join(defect.message for defect in preview.defects)
    if preview.risk != draft.risk:
        return f"stored Risk is {preview.risk}, draft is {draft.risk}"
    if preview.plan_first != parse_intake(draft.body, draft.labels).plan_first:
        return f"stored Plan first is {preview.plan_first}"
    if (set(preview.dependencies), set(preview.conflicts), set(preview.paths)) != (
        native,
        expected.conflicts_with,
        expected.touches,
    ):
        return "intake preview reads different gates than the feeder"
    return None


def _intake_for(
    tracker: Tracker,
    drafts: Sequence[DraftTicket],
    client: TrackerClient | LinearTrackerClient,
    intake_labels: Mapping[str, str] | None,
    intake_states: Mapping[str, str] | None,
) -> dict[str, str]:
    if tracker == "github":
        if intake_states is not None:
            raise PublishError("intake_states are Linear workflow states; a GitHub initiative takes intake_labels")
        labels = {repo.strip().lower(): label for repo, label in (intake_labels or {}).items()}
        return {d.ticket.id: labels.get(d.ticket.repo, DEFAULT_INTAKE_LABEL) for d in drafts}
    if intake_labels is not None:
        raise PublishError("intake_labels are GitHub labels; a Linear initiative takes intake_states")
    if not callable(getattr(client, "add_linear_blocker", None)):
        raise PublishError("Linear client cannot add native blocks relations (no add_linear_blocker)")
    states = {repo.strip().lower(): state for repo, state in (intake_states or {}).items()}
    for repo in sorted({d.ticket.repo for d in drafts}):
        if not isinstance(states.get(repo), str) or not states[repo].strip():
            raise PublishError(f"repo {repo} has no Linear intake state")
    return {d.ticket.id: states[d.ticket.repo] for d in drafts}


def _keyed(body: str, key: str) -> str:
    if extract_program_key(body) is not None:
        return body
    return body.rstrip("\r\n") + "\n\n" + program_key_marker(key) + "\n"


def _match_labels(matches: Sequence[StoredTicket]) -> str:
    first_repo = matches[0].repo
    return ", ".join(
        f"#{ticket.external_id}" if index and ticket.repo == first_repo else f"{ticket.repo}#{ticket.external_id}"
        for index, ticket in enumerate(matches)
    )


def _create_or_adopt(
    client: TrackerClient | LinearTrackerClient,
    draft: DraftTicket,
    key: str,
    halt: Callable[[str, str], ReadbackMismatchError],
    pending: Callable[[], None],
) -> StoredTicket:
    tid, repo = draft.ticket.id, draft.ticket.repo

    def lookup() -> StoredTicket | None:
        found = tuple(client.find_by_program_key(repo, key))
        if len(found) > 1:
            raise halt(tid, f"program key {key} matches {_match_labels(found)}")
        if not found:
            return None
        adopted = found[0]
        if adopted.repo != repo:
            raise halt(tid, f"lookup returned {adopted.repo}#{adopted.external_id}, expected repo {repo}")
        try:
            stored_key = extract_program_key(adopted.body)
        except PublishError as exc:
            raise halt(tid, str(exc)) from exc
        if stored_key != key:
            raise halt(
                tid, f"adopted {adopted.repo}#{adopted.external_id} has program key {stored_key}, expected {key}"
            )
        return adopted

    if (adopted := lookup()) is not None:
        return adopted
    body = _keyed(draft.body, key)
    try:
        return client.create_ticket(repo, title=draft.title, body=body, labels=draft.labels, program_key=key)
    except AmbiguousCreateError:
        pending()
        if (adopted := lookup()) is not None:
            return adopted
    try:
        return client.create_ticket(repo, title=draft.title, body=body, labels=draft.labels, program_key=key)
    except AmbiguousCreateError as exc:
        if (adopted := lookup()) is not None:
            return adopted
        raise halt(tid, f"create for {key} stayed ambiguous after one retry") from exc


def _stored_identity_problem(entry: ManifestEntry, stored: StoredTicket) -> str | None:
    if (stored.repo, stored.external_id) != (entry.repo, entry.external_id):
        return f"read back {stored.repo}#{stored.external_id}, expected {entry.repo}#{entry.external_id}"
    try:
        stored_key = extract_program_key(stored.body)
    except PublishError as exc:
        return str(exc)
    if stored_key != entry.program_key:
        return f"stored {stored.repo}#{stored.external_id} has program key {stored_key}, expected {entry.program_key}"
    return None


def _check_resume(
    resume: PublishManifest,
    plan: BatchPlan,
    drafts: Sequence[DraftTicket],
    keys: Mapping[str, str],
) -> None:
    if resume.initiative_id != plan.initiative_id:
        raise PublishError(f"resume manifest is for initiative {resume.initiative_id}, not {plan.initiative_id}")
    if resume.tracker != plan.tracker:
        raise PublishError(f"resume manifest is for tracker {resume.tracker}, not {plan.tracker}")
    if len(set(resume.activated)) != len(resume.activated):
        raise PublishError(f"resume manifest activated repeats a ticket: {list(resume.activated)}")
    if set(resume.activated) != {tid for tid, entry in resume.entries.items() if entry.activated}:
        raise PublishError(
            f"resume manifest activated {list(resume.activated)} disagrees with the entries marked activated"
        )
    if incompatible := [tid for tid in resume.activated if tid not in plan.batch]:
        raise PublishError(
            f"resume manifest already activated {', '.join(incompatible)}, "
            f"which is not in planned batch {', '.join(plan.batch) or '(none)'}"
        )
    by_id = {draft.ticket.id: draft for draft in drafts}
    linear = plan.tracker == "linear"
    seen_ids: dict[tuple[str, str], str] = {}
    for tid, entry in resume.entries.items():
        if entry.ticket_id != tid:
            raise PublishError(f"resume manifest entry {tid} has ticket_id {entry.ticket_id!r}")
        draft = by_id.get(tid)
        if draft is None:
            raise PublishError(f"resume manifest names unknown ticket {tid}")
        if entry.repo != draft.ticket.repo:
            raise PublishError(f"{tid}: resume manifest repo is {entry.repo}, draft repo is {draft.ticket.repo}")
        if entry.program_key != keys[tid]:
            raise PublishError(f"{tid}: resume manifest program key is {entry.program_key}, expected {keys[tid]}")
        if entry.activated and (entry.external_id is None or not entry.readback_verified):
            raise PublishError(f"{tid}: activated resume entry needs an external_id and readback_verified")
        if entry.external_id is not None:
            _text(entry.external_id, f"entries[{tid}].external_id")
            unique = ("", entry.external_id) if linear else (entry.repo, entry.external_id)
            if (other := seen_ids.get(unique)) is not None:
                raise PublishError(f"{tid}: resume manifest shares external_id {entry.external_id} with {other}")
            seen_ids[unique] = tid


def _read_resumed(
    client: TrackerClient | LinearTrackerClient,
    entry: ManifestEntry,
    halt: Callable[[str, str], ReadbackMismatchError],
) -> StoredTicket:
    stored = client.read_ticket(entry.repo, entry.external_id)
    if (problem := _stored_identity_problem(entry, stored)) is not None:
        raise halt(entry.ticket_id, problem)
    return stored


def stage_publish(
    initiative_id: str,
    drafts: Sequence[DraftTicket],
    configs: Mapping[str, FactoryConfig],
    client: TrackerClient | LinearTrackerClient,
    *,
    authorization: PublishAuthorization | None,
    intake_labels: Mapping[str, str] | None = None,
    intake_states: Mapping[str, str] | None = None,
    done: Iterable[str] = (),
    in_flight: Iterable[str] = (),
    blocked: Iterable[str] = (),
    search_budget: int = DEFAULT_SEARCH_BUDGET,
    resume_manifest: PublishManifest | None = None,
) -> PublishManifest:
    """Create every draft inactive, write real ids into its gate lines (and, on Linear, wire native blocks
    relations), read all of them back, then activate only the planned batch. Any readback mismatch halts
    before the first activation. A repo the client lacks permissions on halts before the first tracker call;
    a permission error later halts with every ticket created and activated so far in `PublishHalted.manifest`,
    plus any ticket whose create was ambiguous, kept with no external id until a lookup finds it. Passing a
    validated `resume_manifest` reads prior ids directly and skips already-activated entries."""
    done, in_flight = tuple(done), tuple(in_flight)
    if prior := sorted({*done, *in_flight}):
        raise PublishError(f"{', '.join(prior)}: prior work has no tracker id to keep; publish it before staging")
    plan = plan_batch(
        initiative_id,
        drafts,
        configs,
        authorization=authorization,
        done=done,
        in_flight=in_flight,
        blocked=blocked,
        search_budget=search_budget,
    )
    linear = plan.tracker == "linear"
    configs = {repo.strip().lower(): config for repo, config in configs.items()}
    intake = _intake_for(plan.tracker, drafts, client, intake_labels, intake_states)
    try:
        keys = {d.ticket.id: program_key(initiative_id, d.ticket.id) for d in drafts}
    except ValueError as exc:
        raise PublishError(str(exc)) from exc
    linear_drafts = frozenset(keys) if linear else None
    if linear:
        prefix = "Z" * (max(map(len, keys)) + 1)
        provisional = {d.ticket.id: Ref("linear", d.ticket.repo, f"{prefix}-{n}") for n, d in enumerate(drafts, 1)}
    else:
        provisional = {d.ticket.id: github_ref(d.ticket.repo, n) for n, d in enumerate(drafts, 1)}
    for draft in drafts:
        tid = draft.ticket.id
        _preflight(draft, keys[tid], None if linear else intake[tid], provisional, linear_drafts)
    if resume_manifest is not None:
        _check_resume(resume_manifest, plan, drafts, keys)

    entries: dict[str, ManifestEntry] = dict(resume_manifest.entries) if resume_manifest is not None else {}
    activated: list[str] = list(resume_manifest.activated) if resume_manifest is not None else []

    def manifest(**changes: object) -> PublishManifest:
        return replace(
            PublishManifest(
                initiative_id, plan.tracker, plan, MappingProxyType(dict(entries)), tuple(activated)
            ),
            **changes,
        )

    def halt(tid: str, problem: str) -> ReadbackMismatchError:
        reason = _halt_reason(f"{tid}: {problem}")
        return ReadbackMismatchError(reason, manifest(halted=True, halt_reason=reason))

    try:
        for repo in sorted({draft.ticket.repo for draft in drafts}):
            client.check_permissions(repo)
        _publish(client, drafts, plan, configs, intake, keys, linear_drafts, entries, activated, halt)
    except PublishHalted:
        raise
    except TrackerPermissionError as exc:
        reason = f"missing tracker permission: {_halt_reason(str(exc)) or type(exc).__name__}"
        raise PublishHalted(reason, manifest(halted=True, halt_reason=reason)) from exc
    except PublishError as exc:
        reason = _halt_reason(str(exc)) or type(exc).__name__
        raise PublishHalted(reason, manifest(halted=True, halt_reason=reason)) from exc
    return manifest()


def _halt_reason(reason: str) -> str:
    return " ".join(reason.split())


def _valid_external_id(external_id: str, linear: bool) -> bool:
    return bool(_LINEAR_ID.fullmatch(external_id)) if linear else external_id.isdigit() and int(external_id) > 0


def _publish(
    client: TrackerClient | LinearTrackerClient,
    drafts: Sequence[DraftTicket],
    plan: BatchPlan,
    configs: Mapping[str, FactoryConfig],
    intake: Mapping[str, str],
    keys: Mapping[str, str],
    linear_drafts: frozenset[str] | None,
    entries: dict[str, ManifestEntry],
    activated: list[str],
    halt: Callable[[str, str], ReadbackMismatchError],
) -> None:
    linear = linear_drafts is not None
    taken: dict[tuple[str, str], str] = {
        ("", entry.external_id) if linear else (entry.repo, entry.external_id): tid
        for tid, entry in entries.items()
        if entry.external_id is not None
    }
    created: dict[str, StoredTicket] = {}
    order = _topological(drafts)
    for draft in order:
        tid, repo = draft.ticket.id, draft.ticket.repo
        resumed = entries.get(tid)
        if resumed is None or resumed.external_id is None:
            continue
        stored = _read_resumed(client, resumed, halt)
        if not _valid_external_id(stored.external_id, linear) or stored.repo != repo:
            raise halt(tid, f"tracker returned {stored.repo}#{stored.external_id}")
        if resumed.activated and not stored.active:
            raise halt(tid, f"activated ticket {stored.repo}#{stored.external_id} is no longer active")
        entries[tid] = replace(resumed, protected_reasons=plan.protected_review.get(tid, ()))
        created[tid] = stored

    for draft in order:
        tid, repo = draft.ticket.id, draft.ticket.repo
        if tid in created:
            continue
        entry = ManifestEntry(tid, repo, keys[tid], protected_reasons=plan.protected_review.get(tid, ()))
        stored = _create_or_adopt(client, draft, keys[tid], halt, lambda: entries.__setitem__(tid, entry))
        if not _valid_external_id(stored.external_id, linear) or stored.repo != repo:
            raise halt(tid, f"tracker returned {stored.repo}#{stored.external_id}")
        unique = ("", stored.external_id) if linear else (repo, stored.external_id)
        if taken.get(unique) not in (None, tid):
            raise halt(tid, f"tracker reused {repo}#{stored.external_id}")
        entries[tid] = replace(entry, external_id=stored.external_id)
        taken[unique] = tid
        created[tid] = stored

    if linear:
        refs = {tid: Ref("linear", entry.repo, entry.external_id) for tid, entry in entries.items()}
    else:
        refs = {tid: github_ref(entry.repo, entry.external_id) for tid, entry in entries.items()}
    for draft in order:
        tid, repo = draft.ticket.id, draft.ticket.repo
        dependencies, conflicts = _gate_refs(draft, refs, linear_drafts)
        body = _resolved_body(draft, dependencies, conflicts, keys[tid])
        entry = entries[tid]
        if entry.activated:
            if not _matches_activated(draft, dependencies, conflicts, keys[tid], created[tid].body):
                raise halt(tid, "activated ticket body differs from resolved draft")
            entries[tid] = replace(entry, dependencies=dependencies, conflicts=conflicts)
            continue
        entry = entries[tid] = replace(entry, dependencies=dependencies, conflicts=conflicts)
        if body != created[tid].body:
            entries[tid] = replace(entry, readback_verified=False)
            client.update_ticket(repo, entry.external_id, body=body)

    if linear:
        for draft in order:
            tid = draft.ticket.id
            entry = entries[tid]
            if entry.activated:
                continue
            existing = {key for key, _ in created[tid].linear_blocked_by}
            for dependency in entry.dependencies:
                if dependency.key not in existing:
                    entries[tid] = replace(entries[tid], readback_verified=False)
                    client.add_linear_blocker(entry.repo, entry.external_id, blocker_id=dependency.key)

    created_ids = frozenset(entry.external_id for entry in entries.values())
    unassigned = linear_drafts - created_ids if linear else None
    verified: dict[str, StoredTicket] = {}
    for draft in order:
        tid, repo = draft.ticket.id, draft.ticket.repo
        entry = entries[tid]
        stored = client.read_ticket(repo, entry.external_id)
        if entry.activated:
            problem = _stored_identity_problem(entry, stored) or (
                None if stored.active else f"activated ticket {stored.repo}#{stored.external_id} is no longer active"
            )
        else:
            problem = _readback_problem(draft, entry, stored, configs[repo], intake[tid], unassigned, created_ids)
        if problem is not None:
            if not entry.activated:
                entries[tid] = replace(entry, readback_verified=False)
            raise halt(tid, problem)
        entries[tid] = replace(entry, readback_verified=True)
        verified[tid] = stored

    by_id = {draft.ticket.id: draft for draft in drafts}
    for tid in plan.batch:
        entry = entries[tid]
        if entry.activated:
            continue
        if linear:
            stored = client.activate_ticket(entry.repo, entry.external_id, state=intake[tid])
            if stored.state != intake[tid]:
                raise halt(tid, f"activation left state {stored.state!r}, not intake state {intake[tid]!r}")
            kept = Counter(stored.linear_blocked_by) == Counter(verified[tid].linear_blocked_by)
        else:
            stored = client.activate_ticket(entry.repo, entry.external_id, label=intake[tid])
            if intake[tid] not in stored.labels:
                raise halt(tid, f"activation did not apply intake label {intake[tid]}")
            kept = stored.state == "open"
        if not (
            stored.active
            and kept
            and stored.body == verified[tid].body
            and all(_has_label(stored.labels, label) for label in by_id[tid].labels)
        ):
            raise halt(tid, "activation changed the stored ticket")
        entries[tid] = replace(entry, activated=True)
        activated.append(tid)
