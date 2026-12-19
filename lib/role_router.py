"""Central pstack benchmark-driven role router (E2-4).

Loads `config/routing.yml` and resolves the highest-ranked eligible
`(harness, model, effort)` for every factory and pstack role across Claude,
Codex, Gemini, and Cursor, with:

- budget ladder (`unlimited`, `large`, `medium`, `small`),
- mechanical cross-family review enforcement (filtering out any candidate
  whose resolved model family matches the builder's family, failing closed),
- automatic filtering of refused or unavailable harnesses,
- per-repo `factory.md` override precedence and legacy `builder:`/`reviewer:`
  fallback when `config/routing.yml` is absent or specifies `inherit`, and
- strict token validation before adding model/effort flags to harness argv.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal, get_args

import yaml

from lib import exposure, harnesses
from lib.checkout_sha import STARTED_SHA, Unsynchronized, synchronized
from lib.factory_md import FactoryConfig, FactoryRouting, resolved_family
from lib.load import Finding, load_yaml
from lib.pstack_pin import ROOT
from lib.schema import (
    EFFORT_OPTION_HARNESSES,
    EFFORTS,
    GEMINI_MODELS_WITHOUT_EFFORT,
    MODEL_TOKEN,
    routed_slot,
)

ROUTING_PATH = Path("config") / "routing.yml"

BUDGETS: tuple[str, ...] = ("unlimited", "large", "medium", "small")
_EFFORT_RANK: dict[str, int] = {name: idx for idx, name in enumerate(EFFORTS)}
EFFORT_CEILING_BY_BUDGET: dict[str, str] = {
    "unlimited": "max",
    "large": "xhigh",
    "medium": "high",
    "small": "medium",
}

KNOWN_HARNESSES: tuple[str, ...] = ("claude", "codex", "cursor", "gemini")
WAITER_BOTS: Mapping[str, str] = MappingProxyType({harness: f"{harness}-bot" for harness in KNOWN_HARNESSES})

PLAN_ROLES = ("plan", "plan:light")
ROLE_SLOTS: tuple[str, ...] = (
    "orchestrate",
    *PLAN_ROLES,
    "build",
    "build:feature",
    "build:bug",
    "build:refactor",
    "build:perf",
    "review",
    "qa",
    "helper:deep",
    "helper:standard",
    "helper:fast",
    "helper:panel",
)
_ROLE_SET = frozenset(ROLE_SLOTS)

_TOP_KEYS = frozenset({"budget", "roles", "budget_overrides", "shares"})
_CANDIDATE_KEYS = frozenset({"harness", "model", "effort"})
_MODEL_TOKEN = MODEL_TOKEN
_SHARE_HARNESSES = frozenset({"gemini"})
_SHARE_FIELDS: Mapping[str, Literal["fraction", "count"]] = MappingProxyType({
    "build": "fraction",
    "review": "fraction",
    "min_headroom": "fraction",
    "max_builds_in_flight": "count",
})
_SHARE_RULES: Mapping[str, str] = MappingProxyType({
    "fraction": "a number from 0 to 1",
    "count": "a whole number of at least 0",
})


class RoutingError(ValueError):
    """Raised when a role cannot be routed safely (fail closed)."""


class RoutingConfigError(RoutingError):
    """routing.yml itself failed to load: a fleet-wide fault, not one ticket's."""


class RoutingDeferred(RoutingError):
    """Routing waits for this process to restart; the ticket itself is not at fault."""


@dataclass(frozen=True)
class Candidate:
    harness: str
    model: str | None = None
    effort: str | None = None


SlotEntry = tuple[Candidate, ...] | Literal["inherit"]


@dataclass(frozen=True)
class HarnessShares:
    build: float = 0.0
    review: float = 0.0
    min_headroom: float = 0.15
    max_builds_in_flight: int = 2


@dataclass(frozen=True)
class RoutingConfig:
    budget: str
    roles: Mapping[str, SlotEntry]
    budget_overrides: Mapping[str, Mapping[str, SlotEntry]] = MappingProxyType({})
    shares: Mapping[str, HarnessShares] = MappingProxyType({})
    saved_pools: Mapping[str, tuple[Candidate, ...]] = MappingProxyType({})

    def share(self, harness: str, role: Literal["build", "review"]) -> float:
        shares = self.shares.get(harness)
        return 0.0 if shares is None else getattr(shares, role)


@dataclass(frozen=True)
class ResolvedSlot:
    role: str
    harness: str
    model: str | None
    effort: str | None
    family: str
    budget: str
    source: str
    draw: Draw | None = None


def family_for(harness: str, model: str | None) -> tuple[str | None, str | None]:
    """Return `(resolved_family, hint_family)` across Claude, Codex, Gemini, and Cursor."""
    return resolved_family(harness, model)


def _validate_candidate(
    raw: object,
    where: str,
    findings: list[Finding],
) -> Candidate | None:
    if not isinstance(raw, dict):
        findings.append(Finding("error", f"{where} must be a mapping"))
        return None
    unknown = sorted(str(k) for k in set(raw) - _CANDIDATE_KEYS)
    for key in unknown:
        findings.append(Finding("error", f"unknown field {where}.{key!r}"))
    harness = raw.get("harness")
    ok = True
    if not isinstance(harness, str) or harness not in KNOWN_HARNESSES:
        findings.append(
            Finding(
                "error",
                f"{where}.harness must be one of {', '.join(KNOWN_HARNESSES)}",
            )
        )
        ok = False
    model = raw.get("model")
    if model is not None:
        if not isinstance(model, str) or _MODEL_TOKEN.fullmatch(model) is None:
            findings.append(Finding("error", f"{where}.model must be a valid model name"))
            ok = False
    effort = raw.get("effort")
    if effort is not None:
        if not isinstance(effort, str) or effort not in EFFORTS:
            findings.append(
                Finding("error", f"{where}.effort must be one of {', '.join(EFFORTS)}")
            )
            ok = False
    if not ok or not isinstance(harness, str):
        return None
    fam, hint_fam = family_for(harness, model if isinstance(model, str) else None)
    if fam is not None and hint_fam is not None and fam != hint_fam:
        findings.append(
            Finding(
                "error",
                f"{where}.model {model!r} contradicts harness {harness!r} ({fam} vs {hint_fam})",
            )
        )
        return None
    if harness == "cursor" and fam is None:
        findings.append(
            Finding(
                "error",
                f"{where}: cursor candidate requires a model naming a known family (claude*/gpt*/o<n>/gemini*/grok*)",
            )
        )
        return None
    return Candidate(
        harness=harness,
        model=model if isinstance(model, str) else None,
        effort=effort if isinstance(effort, str) else None,
    )


def _validate_slots_map(
    raw: object,
    prefix: str,
    findings: list[Finding],
) -> dict[str, SlotEntry]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        findings.append(Finding("error", f"{prefix} must be a mapping"))
        return {}
    parsed: dict[str, SlotEntry] = {}
    for role, entry in raw.items():
        if not isinstance(role, str) or role not in _ROLE_SET:
            findings.append(Finding("error", f"unknown routing role {prefix}.{role!r}"))
            continue
        if entry == "inherit":
            parsed[role] = "inherit"
            continue
        if not isinstance(entry, list) or not entry:
            findings.append(
                Finding("error", f"{prefix}.{role} must be 'inherit' or a non-empty candidate list")
            )
            continue
        candidates: list[Candidate] = []
        for idx, item in enumerate(entry):
            cand = _validate_candidate(item, f"{prefix}.{role}[{idx}]", findings)
            if cand is not None:
                candidates.append(cand)
        if candidates:
            parsed[role] = tuple(candidates)
    return parsed


def _share_value_ok(kind: Literal["fraction", "count"], value: object) -> bool:
    if isinstance(value, bool):
        return False
    if kind == "count":
        return isinstance(value, int) and value >= 0
    return isinstance(value, (int, float)) and math.isfinite(value) and 0 <= value <= 1


def _validate_shares(raw: object, findings: list[Finding]) -> dict[str, HarnessShares]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        findings.append(Finding("error", "shares must be a mapping"))
        return {}
    parsed: dict[str, HarnessShares] = {}
    for harness, block in raw.items():
        if harness not in _SHARE_HARNESSES:
            findings.append(
                Finding("error", f"shares.{harness!r} must be one of {', '.join(sorted(_SHARE_HARNESSES))}")
            )
            continue
        where = f"shares.{harness}"
        if not isinstance(block, dict):
            findings.append(Finding("error", f"{where} must be a mapping"))
            continue
        for key in sorted(str(k) for k in set(block) - set(_SHARE_FIELDS)):
            findings.append(Finding("error", f"unknown field {where}.{key!r}"))
        values = {key: block[key] for key in _SHARE_FIELDS if key in block}
        bad = [key for key, value in values.items() if not _share_value_ok(_SHARE_FIELDS[key], value)]
        for key in bad:
            findings.append(Finding("error", f"{where}.{key} must be {_SHARE_RULES[_SHARE_FIELDS[key]]}"))
        if not bad:
            parsed[harness] = HarnessShares(**values)
    return parsed


def parse_routing_yml(text: str) -> tuple[RoutingConfig | None, list[Finding]]:
    try:
        data = load_yaml(text)
    except (ValueError, yaml.YAMLError) as exc:
        return None, [Finding("error", f"invalid routing YAML: {exc}")]
    if not isinstance(data, dict):
        return None, [Finding("error", "routing.yml must be a mapping")]
    findings: list[Finding] = []
    for key in sorted(str(k) for k in set(data) - _TOP_KEYS):
        findings.append(Finding("error", f"unknown field {key!r}"))
    budget = data.get("budget", "medium")
    if not isinstance(budget, str) or budget not in BUDGETS:
        findings.append(
            Finding("error", f"budget must be one of {', '.join(BUDGETS)}")
        )
        budget = "medium"
    if "roles" not in data:
        findings.append(Finding("error", "missing required field 'roles'"))
        roles: dict[str, SlotEntry] = {}
    else:
        roles = _validate_slots_map(data.get("roles"), "roles", findings)
    overrides: dict[str, Mapping[str, SlotEntry]] = {}
    raw_overrides = data.get("budget_overrides")
    if raw_overrides is not None:
        if not isinstance(raw_overrides, dict):
            findings.append(Finding("error", "budget_overrides must be a mapping"))
        else:
            for tier, slot_map in raw_overrides.items():
                if not isinstance(tier, str) or tier not in BUDGETS:
                    findings.append(
                        Finding(
                            "error",
                            f"budget_overrides.{tier!r} must be one of {', '.join(BUDGETS)}",
                        )
                    )
                    continue
                overrides[tier] = MappingProxyType(
                    _validate_slots_map(slot_map, f"budget_overrides.{tier}", findings)
                )
    shares = _validate_shares(data.get("shares"), findings)
    if any(f.severity == "error" for f in findings):
        return None, findings
    return (
        RoutingConfig(
            budget=budget,
            roles=MappingProxyType(roles),
            budget_overrides=MappingProxyType(overrides),
            shares=MappingProxyType(shares),
        ),
        findings,
    )


def load_routing_yml(path: Path = ROOT / ROUTING_PATH) -> tuple[RoutingConfig | None, list[Finding]]:
    if not path.is_file():
        return None, [Finding("error", "file not found")]
    return parse_routing_yml(path.read_text(encoding="utf-8"))


def central_routing(path: Path | None = None) -> RoutingConfig | None:
    """The shipped routing table, None when absent. Raises RoutingError when invalid.

    With no path, the table is routing.yml as the commit this process loaded has it:
    once self-deploy moves the checkout on, or while this process cannot synchronize
    with self-deploy, the last copy read with the loaded commit's HEAD.
    Raises RoutingDeferred when this process has no such copy.
    """
    global _snapshot
    if path is not None:
        return _parsed_routing(_read(path), str(path))
    path = ROOT / ROUTING_PATH
    if not _pair():
        raise deferred_error()
    source = f"{path} as of {(STARTED_SHA or 'unknown')[:12]}"
    try:
        sha, text = synchronized(lambda: _read(path), ROOT)
    except Unsynchronized:
        pass
    else:
        if _on_loaded_commit(sha):
            _snapshot, source = text, str(path)
    return _parsed_routing(_snapshot, source)


def routing_paired() -> bool:
    """True once this process has paired routing.yml with the commit it loaded.
    Raises OSError when routing.yml cannot be read."""
    return _pair()


def deferred_error() -> RoutingDeferred:
    return RoutingDeferred(
        f"{ROOT / ROUTING_PATH}: this process could not pair routing with the commit it loaded; "
        "waiting for the checkout lock or a restart"
    )


def routing_deferred(error: BaseException | None) -> bool:
    """`error` or an exception it was raised from is a RoutingDeferred."""
    while error is not None:
        if isinstance(error, RoutingDeferred):
            return True
        error = error.__cause__
    return False


def _read(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.is_file() else None


def _pair() -> bool:
    global _PAIRED, _snapshot
    if _PAIRED:
        return True
    try:
        sha, text = synchronized(lambda: _read(ROOT / ROUTING_PATH), ROOT)
    except Unsynchronized:
        return False
    if _on_loaded_commit(sha):
        _PAIRED, _snapshot = True, text
    return _PAIRED


def _on_loaded_commit(sha: str | None) -> bool:
    """`sha` is known and names the commit this process loaded. An unknown sha
    cannot tell the loaded commit from one a self-deploy moved the checkout to."""
    return sha is not None and sha == STARTED_SHA


_PAIRED: bool = False
_snapshot: str | None = None
try:
    _pair()
except OSError:
    pass


def _parsed_routing(text: str | None, source: str) -> RoutingConfig | None:
    if text is None:
        return None
    config, findings = parse_routing_yml(text)
    if config is None:
        errors = "; ".join(f.message for f in findings if f.severity == "error")
        raise RoutingConfigError(f"{source}: {errors}")
    return config


def _clamp_effort(effort: str | None, budget: str) -> str | None:
    if effort is None:
        return None
    ceiling = EFFORT_CEILING_BY_BUDGET[budget]
    if _EFFORT_RANK[effort] < _EFFORT_RANK[ceiling]:
        return ceiling
    return effort


def _slot_lookup(
    slots: Mapping[str, SlotEntry],
    role: str,
) -> SlotEntry | None:
    if role in slots:
        return slots[role]
    if role.startswith("build:") and "build" in slots:
        return slots["build"]
    return None


def _central_entry(
    routing: RoutingConfig,
    role: str,
    budget: str,
) -> tuple[SlotEntry | None, Literal["overlay", "budget_overrides", "roles"]]:
    saved = _slot_lookup(routing.saved_pools, role)
    if saved is not None:
        return saved, "overlay"
    tier_entry = _slot_lookup(routing.budget_overrides.get(budget, {}), role)
    if tier_entry is not None:
        return tier_entry, "budget_overrides"
    return _slot_lookup(routing.roles, role), "roles"


def central_pool(config: RoutingConfig, slot: str) -> tuple[Candidate, ...]:
    entry, _ = _central_entry(config, slot, config.budget)
    return () if entry is None or entry == "inherit" else entry


Waiters = Mapping[str, Sequence[str] | None]

ORCHESTRATOR_BOT = "orchestrator"
WAITER_ORDER: tuple[str, ...] = (*WAITER_BOTS.values(), ORCHESTRATOR_BOT)
_BOT_HARNESS: Mapping[str, str] = MappingProxyType({bot: harness for harness, bot in WAITER_BOTS.items()})

DISPATCHER = "dispatcher"
ORCHESTRATOR_WAITER = f"waiter-{ORCHESTRATOR_BOT}.yml"
FACTORY_MD = "factory.md"
LAUNCHERS: Mapping[str, str | None] = MappingProxyType({
    "orchestrate": ORCHESTRATOR_WAITER,
    "plan": DISPATCHER,
    "plan:light": DISPATCHER,
    "build": DISPATCHER,
    "build:feature": DISPATCHER,
    "build:bug": DISPATCHER,
    "build:refactor": DISPATCHER,
    "build:perf": DISPATCHER,
    "review": DISPATCHER,
    "qa": FACTORY_MD,
    "helper:deep": None,
    "helper:standard": None,
    "helper:fast": None,
    "helper:panel": None,
})
_UNKNOWN_RUNS: Mapping[str, str | None] = MappingProxyType(
    {"model": None, "model_source": "unknown", "effort": None, "effort_source": "unknown"})
BUILD_ROLES: tuple[str, ...] = tuple(role for role in ROLE_SLOTS if role.split(":")[0] == "build")
RUNNER_DEFAULT = "runner default"
PICKED_FOR: Mapping[str, str] = MappingProxyType({**dict.fromkeys(PLAN_ROLES, "plans_for"), "review": "reviews_for"})


@dataclass(frozen=True)
class RepoRouting:
    """The factory.md fields routing reads, as the poller last stored them (`lib/project_rules.py`).

    It carries the `FactoryConfig` attributes `slot_pool` reads, so it stands in for one there.
    """

    builder_harness: str
    builder_model: str | None
    reviewer_harness: str
    reviewer_model: str | None
    routing: FactoryRouting | None
    qa: tuple[tuple[str, str | None], ...] = ()

    @classmethod
    def of(cls, config: FactoryConfig) -> RepoRouting:
        runners = () if config.qa is None else tuple((r.name, r.model) for r in config.qa.runners)
        return cls(config.builder_harness, config.builder_model, config.reviewer_harness,
                   config.reviewer_model, config.routing, runners)

    def to_json(self) -> str:
        routing = None if self.routing is None else {
            "budget": self.routing.budget,
            "slots": {role: entry if entry == "inherit" else [list(c) for c in entry]
                      for role, entry in self.routing.slots.items()},
        }
        return json.dumps({"builder": [self.builder_harness, self.builder_model],
                           "reviewer": [self.reviewer_harness, self.reviewer_model],
                           "routing": routing, "qa": [list(runner) for runner in self.qa]})

    @classmethod
    def from_json(cls, text: str) -> RepoRouting:
        data = json.loads(text)
        raw = data["routing"]
        routing = None if raw is None else FactoryRouting(
            budget=raw["budget"],
            slots=MappingProxyType({role: entry if entry == "inherit" else tuple(tuple(c) for c in entry)
                                    for role, entry in raw["slots"].items()}),
        )
        return cls(*data["builder"], *data["reviewer"], routing, tuple(tuple(r) for r in data["qa"]))


Repos = Mapping[str, RepoRouting]


def _sourced(value: str, reached: str | None, waiter: str, routed_by: str = "routing.yml") -> tuple[str | None, str]:
    if value == exposure.UNKNOWN:
        return None, "CLI default"
    return value, routed_by if value == reached else waiter


def _fields(found: dict[str, tuple[str | None, str]]) -> dict:
    return {key: item for field, (value, source) in found.items()
            for key, item in ((field, value), (f"{field}_source", source))}


def _waiter_harness(bot: str, argv: Sequence[str]) -> str | None:
    if bot in _BOT_HARNESS:
        return _BOT_HARNESS[bot]
    names = {Path(word).name for word in argv}
    return next((harness for harness in KNOWN_HARNESSES if any(map(harnesses.get(harness).matches_binary, names))), None)


def _pinned(bot: str, argv: Sequence[str] | None) -> exposure.Chosen | None:
    return None if argv is None else exposure.parsed(argv, _waiter_harness(bot, argv))


def _own(pinned: exposure.Chosen | None, source: str) -> dict:
    if pinned is None:
        return dict(_UNKNOWN_RUNS)
    return _fields({field: _sourced(getattr(pinned, field), None, source) for field in ("model", "effort")})


def _effective(harness: str, model: str | None, effort: str | None, waiter: Sequence[str] | None,
               routed_by: str = "routing.yml") -> dict:
    pinned = None if waiter is None else exposure.parsed(waiter, harness)
    if pinned is None:
        applied = None if waiter is None else routing_reaches(waiter, harness)
        return {**_UNKNOWN_RUNS, "replaced": {}, "applied": applied}
    routed = {"model": model, "effort": effort if harness in EFFORT_FLAG_HARNESSES else None}
    applied = routing_reaches(waiter, harness)
    runs = exposure.parsed(launched_argv(waiter, harness=harness, model=model, effort=effort), harness)
    source = f"waiter-{WAITER_BOTS[harness]}.yml"
    reached = routed if applied else {"model": None, "effort": None}
    found = {field: _sourced(getattr(runs, field), reached[field], source, routed_by) for field in routed}
    replaced = {field: getattr(pinned, field) for field, value in routed.items()
                if found[field][1] == routed_by and getattr(pinned, field) not in (exposure.UNKNOWN, value)}
    return {**_fields(found), "replaced": replaced, "applied": applied}


def _status(argv: Sequence[str] | None, pinned: exposure.Chosen | None) -> str:
    if argv is None:
        return "missing"
    return "opaque" if pinned is None else "ok"


def _candidate(rank: int, cand: Candidate, effort: str | None) -> dict:
    return {"rank": rank, "harness": cand.harness, "model": cand.model,
            "family": family_for(cand.harness, cand.model)[0], "effort": effort, "configured": cand.effort}


@dataclass(frozen=True)
class RoutedPool:
    efforts_run: tuple[tuple[Candidate, str | None], ...]
    source: SlotSource | Literal["overlay"]
    budget: str


def _routed_pool(config: RoutingConfig, role: str, factory: RepoRouting | None) -> RoutedPool:
    budget = _effective_budget(config, factory, None)
    pool, source, clamp = _pool(role, config, factory, budget)
    efforts_run = tuple((cand, _clamp_effort(cand.effort, budget) if clamp else cand.effort) for cand in pool)
    if source == "routing.yml" and _slot_lookup(config.saved_pools, role) is not None:
        return RoutedPool(efforts_run, "overlay", budget)
    return RoutedPool(efforts_run, source, budget)


def _repo_entry(config: RoutingConfig, repo: str, routed: RoutedPool, rank: int, waiters: Waiters) -> dict:
    cand, effort = routed.efforts_run[rank - 1]
    routed_by = {"routing.yml": "routing.yml", "overlay": "saved pool"}.get(routed.source, FACTORY_MD)
    waiter = waiters.get(WAITER_BOTS[cand.harness])
    return {"repo": repo, "source": routed.source,
            "budget": routed.budget if routed.source == "routing.yml" and routed.budget != config.budget else None,
            "harness": cand.harness, "model": cand.model, "effort": effort, "configured": cand.effort,
            "effective": _effective(cand.harness, cand.model, effort, waiter, routed_by)}


def _repo_lines(config: RoutingConfig, role: str, repos: Repos, waiters: Waiters) -> list[dict]:
    central = _routed_pool(config, role, None).efforts_run
    found = []
    for repo, facts in repos.items():
        if facts.routing is None:
            continue
        routed = _routed_pool(config, role, facts)
        rank = _first(routed, _eligible)
        if rank is None or (routed.source in ("routing.yml", "overlay") and routed.efforts_run == central):
            continue
        found.append(_repo_entry(config, repo, routed, rank, waiters))
    return found


def _qa_runners(repos: Repos) -> list[dict]:
    return [{"repo": repo, "runner": name, "model": model, "model_source": RUNNER_DEFAULT if model is None
             else FACTORY_MD, "effort": None, "effort_source": RUNNER_DEFAULT}
            for repo, facts in repos.items() for name, model in facts.qa]


def _role_row(config: RoutingConfig, role: str, waiters: Waiters, pinned: Mapping[str, exposure.Chosen | None],
              repos: Repos) -> dict:
    entry, source = _central_entry(config, role, config.budget)
    launch = LAUNCHERS[role]
    pool = () if entry is None or entry == "inherit" else entry
    candidates = [_candidate(rank, cand, _clamp_effort(cand.effort, config.budget) if source == "roles" else cand.effort)
                  for rank, cand in enumerate(pool, 1)]
    row = {"role": role, "source": "unset" if entry is None else "inherit" if entry == "inherit" else source,
           "launch": launch, "candidates": candidates}
    if launch == DISPATCHER:
        for cand in candidates:
            waiter = waiters.get(WAITER_BOTS[cand["harness"]])
            cand["effective"] = _effective(cand["harness"], cand["model"], cand["effort"], waiter,
                                           "saved pool" if source == "overlay" else "routing.yml")
        if role not in PICKED_FOR:
            row["repos"] = _repo_lines(config, role, repos, waiters)
    elif launch == ORCHESTRATOR_WAITER:
        row["runs"] = _own(pinned.get(ORCHESTRATOR_BOT), ORCHESTRATOR_WAITER)
    elif launch == FACTORY_MD:
        row["runners"] = _qa_runners(repos)
    return row


def _eligible(cand: Candidate, excluded: str | None = None) -> bool:
    family, hint = family_for(cand.harness, cand.model)
    return family is not None and hint in (None, family) and family != excluded


def _first(routed: RoutedPool, keep: Callable[[Candidate], bool]) -> int | None:
    return next((rank for rank, (cand, _) in enumerate(routed.efforts_run, 1) if keep(cand)), None)


def _takes(slot: str, builder: Candidate | None) -> Callable[[Candidate], bool]:
    if slot in PLAN_ROLES:
        return lambda cand: builder is not None and cand.harness == builder.harness and _eligible(cand)
    excluded = None if builder is None else family_for(builder.harness, builder.model)[0]
    return lambda cand: _eligible(cand, excluded)


def _picks(config: RoutingConfig, slot: str, factory: RepoRouting | None) -> tuple[list[dict], RoutedPool]:
    """Which `slot` candidate each build kind's job runs: a plan on its builder's harness, else the build pick
    plans; a review outside its builder's family."""
    pool = _routed_pool(config, slot, factory)
    picks = []
    for role in BUILD_ROLES:
        builds = _routed_pool(config, role, factory)
        at = _first(builds, _eligible)
        builder = None if at is None else builds.efforts_run[at - 1][0]
        picks.append({"build": role, "builder": None if builder is None else builder.harness,
                      "rank": _first(pool, _takes(slot, builder))})
    return picks, pool


def _picked(slot: str, picks: list[dict], pool: RoutedPool) -> tuple:
    """What a `slot` job runs for each build kind. A plan line also names its builder's harness."""
    return pool.source, [(entry["build"], slot in PLAN_ROLES and entry["builder"],
                          entry["rank"] and pool.efforts_run[entry["rank"] - 1]) for entry in picks]


def _repo_picks(config: RoutingConfig, slot: str, repos: Repos, waiters: Waiters,
                central: tuple) -> tuple[list[dict], list[dict]]:
    """Each repository whose `slot` picks differ from routing.yml's: a line per picked candidate naming the
    build kinds it runs for, and the build kinds no candidate runs for."""
    lines, unpicked = [], []
    for repo, facts in repos.items():
        if facts.routing is None:
            continue
        mine, pool = _picks(config, slot, facts)
        if _picked(slot, mine, pool) == central:
            continue
        for rank in range(1, len(pool.efforts_run) + 1):
            builds = [entry["build"] for entry in mine if entry["rank"] == rank]
            if builds:
                lines.append({**_repo_entry(config, repo, pool, rank, waiters), PICKED_FOR[slot]: builds})
        unpicked.extend({"repo": repo, **entry} for entry in mine if entry["rank"] is None)
    return lines, unpicked


def _plan_on_builders(config: RoutingConfig, row: dict, repos: Repos, waiters: Waiters) -> None:
    slot = row["role"]
    plans, central = _picks(config, slot, None)
    for cand in row["candidates"]:
        cand["plans_for"] = [entry["build"] for entry in plans if entry["rank"] == cand["rank"]]
    row["repos"], unpicked = _repo_picks(config, slot, repos, waiters, _picked(slot, plans, central))
    row["plans"] = plans + unpicked


def _review_outside_builders(config: RoutingConfig, row: dict, repos: Repos, waiters: Waiters) -> None:
    reviews, central = _picks(config, "review", None)
    row["repos"], row["unreviewed"] = _repo_picks(config, "review", repos, waiters, _picked("review", reviews, central))


def role_matrix(
    path: Path = ROOT / ROUTING_PATH, waiters: Waiters | None = None, repos: Repos | None = None,
    *, apply_pools: Callable[[RoutingConfig], RoutingConfig] | None = None,
) -> dict:
    """Each role's candidates, and what a new job in it runs given the launcher that starts it (`LAUNCHERS`).

    `waiters` maps a bot (`WAITER_ORDER`) to its waiter argv, or None when the waiter config is missing or
    unreadable; None for the whole map means no waiter was looked at. A value an unread or uninterpretable
    waiter decides is unknown. No argv beyond the parsed model and effort reaches the result. `repos` maps a
    repository to its factory.md routing fields as the poller last read them.
    """
    known = waiters or {}
    pinned = {bot: _pinned(bot, argv) for bot, argv in known.items()}
    status = {bot: _status(known[bot], pinned[bot]) for bot in WAITER_ORDER if bot in known}
    if not path.is_file():
        return {"state": "missing", "roles": [], "waiters": status}
    config, findings = parse_routing_yml(path.read_text(encoding="utf-8"))
    if config is None:
        errors = [f.message for f in findings if f.severity == "error"]
        return {"state": "invalid", "errors": errors, "roles": [], "waiters": status}
    if apply_pools is not None:
        config = apply_pools(config)
    rows = {role: _role_row(config, role, known, pinned, repos or {}) for role in ROLE_SLOTS}
    for slot in PLAN_ROLES:
        _plan_on_builders(config, rows[slot], repos or {}, known)
    _review_outside_builders(config, rows["review"], repos or {}, known)
    unrouted = [{"harness": harness, **_own(pinned[bot], f"waiter-{bot}.yml")}
                for harness, bot in WAITER_BOTS.items() if status.get(bot) == "ok"]
    return {"state": "ok", "budget": config.budget, "ceiling": EFFORT_CEILING_BY_BUDGET[config.budget],
            "waiters": status, "unrouted": unrouted, "roles": list(rows.values())}


def _factory_override_entry(factory: FactoryConfig | None, role: str) -> SlotEntry | None:
    if factory is None or factory.routing is None:
        return None
    raw = factory.routing.slots
    key = role if role in raw else ("build" if role.startswith("build:") and "build" in raw else None)
    if key is None:
        return None
    entry = raw[key]
    if entry == "inherit":
        return "inherit"
    return tuple(Candidate(harness=h, model=m, effort=e) for h, m, e in entry)


def _legacy_fallback(factory: FactoryConfig | None, role: str) -> tuple[Candidate, ...]:
    if factory is None:
        return ()
    if role == "review":
        return (Candidate(harness=factory.reviewer_harness, model=factory.reviewer_model),)
    return (Candidate(harness=factory.builder_harness, model=factory.builder_model),)


def _effective_budget(routing: RoutingConfig | None, factory: FactoryConfig | None, budget: str | None) -> str:
    effective = (
        budget
        or (factory.routing.budget if factory is not None and factory.routing is not None else None)
        or (routing.budget if routing is not None else None)
        or "medium"
    )
    if effective not in BUDGETS:
        raise RoutingError(f"unknown budget tier {effective!r}")
    return effective


SlotSource = Literal["factory-override", "routing.yml", "factory-fallback"]


def _pool(
    role: str, routing: RoutingConfig | None, factory: FactoryConfig | None, budget: str
) -> tuple[tuple[Candidate, ...], SlotSource, bool]:
    override = _factory_override_entry(factory, role)
    if override is not None and override != "inherit":
        return override, "factory-override", False
    central, central_source = _central_entry(routing, role, budget) if routing is not None else (None, "roles")
    if central is not None and central != "inherit":
        return central, "routing.yml", central_source == "roles"
    return _legacy_fallback(factory, role), "factory-fallback", False


def slot_pool(
    role: str,
    *,
    routing: RoutingConfig | None = None,
    factory: FactoryConfig | None = None,
    budget: str | None = None,
) -> tuple[tuple[Candidate, ...], SlotSource]:
    """The candidates `resolve_slot` would pick `role` from, in list order, and which pool they are."""
    pool, source, _ = _pool(role, routing, factory, _effective_budget(routing, factory, budget))
    return pool, source


def routed_pool(
    role: str, *, routing: RoutingConfig, factory: FactoryConfig
) -> tuple[tuple[Candidate, ...], SlotSource]:
    budget = _effective_budget(routing, factory, None)
    pool, source, clamp = _pool(role, routing, factory, budget)
    if clamp:
        pool = tuple(replace(c, effort=_clamp_effort(c.effort, budget)) for c in pool)
    return pool, source


def slot_source(
    role: str, *, routing: RoutingConfig | None = None, factory: FactoryConfig | None = None
) -> SlotSource:
    """Which pool `resolve_slot` would pick `role` from. Only a `routing.yml` pool takes a draw."""
    return slot_pool(role, routing=routing, factory=factory)[1]


def resolve_slot(
    role: str,
    *,
    routing: RoutingConfig | None = None,
    factory: FactoryConfig | None = None,
    budget: str | None = None,
    built_by: tuple[str, str | None] | None = None,
    refused_harnesses: Collection[str] = (),
    unavailable_harnesses: Collection[str] = (),
    drawn: Draw | None = None,
    zero_share_harnesses: Collection[str] = (),
    deprioritized_harnesses: Collection[str] = (),
    excluded_families: Collection[str] = (),
) -> ResolvedSlot:
    """Resolve the best eligible `(harness, model, effort)` for `role`.

    Precedence:
    1. Per-repo `factory.md` `routing.slots` override (unless `"inherit"`).
    2. Saved role pool, then `config/routing.yml` (`budget_overrides[budget]` then `roles`, unless `"inherit"`).
    3. Legacy `factory.md` `builder:` / `reviewer:` fallback.

    For `role == "review"` with `built_by` provided, mechanically filters out
    every candidate sharing `built_by`'s model family and fails closed if none
    remains eligible.

    A `drawn` shapes a `routing.yml` pool from its stored fields alone. Its
    `off` harnesses leave the pool. A picked draw moves its harness to the
    front unless it is currently deprioritized. A draw from an explicit share table
    skipped by a guard moves its harness to the back, so it stays a last resort.
    A drawn harness skipped as refused, signed out or usage-held moves to the
    back too, versioned or not. `zero_share_harnesses` sit behind healthy
    positive-share candidates and ahead of `deprioritized_harnesses`
    (guard-skipped fallbacks). A review draw whose harness and model share the
    builder's family is recorded as lost with reason `same-family`, unless a
    guard already skipped it. A review also skips each model whose family is
    in `excluded_families`: the families of code's earlier writers.
    """
    if role not in _ROLE_SET:
        raise RoutingError(f"unknown routing role {role!r}")
    effective_budget = _effective_budget(routing, factory, budget)

    excluded_family: str | None = None
    if role == "review" and built_by is not None:
        builder_harness, builder_model = built_by
        excluded_family, _ = family_for(builder_harness, builder_model)
        if excluded_family is None:
            raise RoutingError(
                f"cannot enforce cross-family review: builder family unresolved for {builder_harness!r} ({builder_model!r})"
            )

    blocked = frozenset(refused_harnesses) | frozenset(unavailable_harnesses)

    pool, source, clamp_budget = _pool(role, routing, factory, effective_budget)

    toggled: list[str] = []
    if source == "routing.yml" and drawn is not None:
        toggled = sorted({c.harness for c in pool} & drawn.off)
        pool = tuple(c for c in pool if c.harness not in drawn.off)

    applied = drawn
    if (
        drawn is not None
        and excluded_family is not None
        and family_for(drawn.harness, drawn.model)[0] == excluded_family
    ):
        applied = replace(drawn, picked=False, skipped_reason=drawn.skipped_reason or "same-family")
    if source == "routing.yml":
        picked_harness: str | None = None
        deprioritized = frozenset(deprioritized_harnesses)
        zero_share = frozenset(zero_share_harnesses)
        if applied is not None:
            if applied.picked and applied.harness not in deprioritized:
                picked_harness = applied.harness
            elif applied.skipped_reason in _HARD_SKIP_REASONS or (
                isinstance(applied.shares_version, int)
                and not applied.shares_defaults
                and applied.skipped_reason in _GUARD_REASONS
            ):
                deprioritized = deprioritized | {applied.harness}
        if picked_harness is not None or deprioritized or zero_share:
            def _tier(candidate: Candidate) -> int:
                if candidate.harness in deprioritized:
                    return 3
                if candidate.harness == picked_harness:
                    return 0
                if candidate.harness in zero_share:
                    return 2
                return 1

            pool = tuple(sorted(pool, key=_tier))

    for candidate in pool:
        if candidate.harness in blocked:
            continue
        fam, hint_fam = family_for(candidate.harness, candidate.model)
        if fam is None:
            continue
        if hint_fam is not None and fam != hint_fam:
            continue
        if (excluded_family is not None and fam == excluded_family) or fam in excluded_families:
            continue
        effort = _clamp_effort(candidate.effort, effective_budget) if clamp_budget else candidate.effort
        return ResolvedSlot(
            role=role,
            harness=candidate.harness,
            model=candidate.model,
            effort=effort,
            family=fam,
            budget=effective_budget,
            source=source,
            draw=applied,
        )

    reasons: list[str] = []
    if excluded_family is not None:
        reasons.append(f"must differ from builder family {excluded_family!r}")
    if excluded_families:
        reasons.append(f"must differ from writer families {', '.join(sorted(excluded_families))}")
    if blocked:
        reasons.append(f"blocked harnesses: {', '.join(sorted(blocked))}")
    if toggled:
        reasons.append(f"toggled off: {', '.join(toggled)}")
    detail = f" ({'; '.join(reasons)})" if reasons else ""
    raise RoutingError(f"no eligible candidate for role {role!r}{detail}")


_BUILD_ROLE_BY_TICKET_TYPE: dict[str, str] = {
    "feature": "build:feature",
    "bug": "build:bug",
    "bug-fix": "build:bug",
    "refactor": "build:refactor",
    "refactoring": "build:refactor",
    "perf": "build:perf",
    "perf-issue": "build:perf",
}


def build_role_for_ticket_type(ticket_type: str | None) -> str:
    return _BUILD_ROLE_BY_TICKET_TYPE.get(ticket_type or "", "build")


REFERENCE_MEAN_WEIGHT = 1.25


@dataclass(frozen=True)
class TicketFacts:
    repo: str
    ticket: int | str
    risk: str | None
    plan_first: bool
    touches: tuple[str, ...] = ()
    ticket_type: str | None = None

    @property
    def weight(self) -> float:
        score = (
            2 * (self.risk == "high")
            + 2 * self.plan_first
            + (len(set(self.touches)) >= 4)
            + (build_role_for_ticket_type(self.ticket_type) != "build:bug")
        )
        return 0.5 + 0.25 * score


@dataclass(frozen=True)
class HeadroomReading:
    window: str
    headroom: float
    observed_at: float


@dataclass(frozen=True)
class GuardFacts:
    refused: bool = False
    signed_out: bool = False
    usage_held: bool = False
    readings: tuple[HeadroomReading, ...] = ()
    builds_in_flight: int = 0


SkipReason = Literal["refused", "signed-out", "usage-held", "low-headroom", "builds-in-flight", "same-family"]
_GUARD_REASONS = frozenset(get_args(SkipReason)) - {"same-family"}
DrawRole = Literal["build", "review", "plan", "orchestrate", "qa"]
_HARD_SKIP_REASONS: frozenset[SkipReason] = frozenset({"refused", "signed-out", "usage-held"})


@dataclass(frozen=True)
class Hardness:
    risk: str | None
    plan_first: bool
    touches: int
    ticket_type: str | None
    weight: float


@dataclass(frozen=True)
class Draw:
    role: DrawRole
    harness: str
    seed: str
    draw: float
    share: float
    chance: float
    picked: bool
    skipped_reason: SkipReason | None
    hardness: Hardness | None = None
    model: str | None = None
    shares_version: Literal["defaults"] | int = "defaults"
    off: frozenset[str] = frozenset()
    shares_defaults: bool = False
    landed: bool | None = None


def _low_headroom(guards: GuardFacts, shares: HarnessShares) -> bool:
    latest = {r.window: r for r in sorted(guards.readings, key=lambda r: (r.observed_at, -r.headroom))}
    return any(r.headroom < shares.min_headroom for r in latest.values())


GuardLookup = Mapping[str, GuardFacts] | Callable[[str], GuardFacts]


def _skip_reason(role: DrawRole, guards: GuardFacts, tracked: HarnessShares | None) -> SkipReason | None:
    if guards.refused:
        return "refused"
    if guards.signed_out:
        return "signed-out"
    if guards.usage_held:
        return "usage-held"
    if tracked is None:
        return None
    if _low_headroom(guards, tracked):
        return "low-headroom"
    if role == "build" and 0 < tracked.max_builds_in_flight <= guards.builds_in_flight:
        return "builds-in-flight"
    return None


def draw(
    role: DrawRole,
    ticket: TicketFacts,
    table: ShareTable,
    pool: Collection[Candidate],
    guards: GuardLookup,
    *,
    shares: Mapping[str, HarnessShares],
    build: Draw | None = None,
    build_pool: Collection[Candidate] = (),
    builder_family: str | None = None,
) -> Draw | None:
    entries = table.entries_for(role)
    off = table.off_for(role)
    same_family = False
    if role == "build":
        chances = build_chances(table, ticket, [c.harness for c in pool])
    elif role == "review":
        review_family = _pool_families(pool)
        same_family = builder_family is not None and all(review_family(e.harness) == builder_family for e in entries)
        made = build is not None and build.skipped_reason is None
        taken = build_chances(table, ticket, [c.harness for c in build_pool]) if made else {}
        chances = review_chances(table, taken, None if same_family else builder_family, build_pool, pool)
    else:
        chances = role_chances(table, role, [c.harness for c in pool])
    entries = tuple(e for e in entries if e.harness in chances)
    if not entries:
        toggled = sorted({c.harness for c in pool} & off)
        if toggled:
            raise RoutingError(f"no eligible candidate for role {role!r} (toggled off: {', '.join(toggled)})")
        return None
    seed = f"{ticket.repo.lower()}#{ticket.ticket}:{role}"
    value = int.from_bytes(hashlib.sha256(seed.encode()).digest()[:8], "big") / 2**64
    entry, landed = _land(entries, chances, value)
    facts = guards.get(entry.harness, GuardFacts()) if isinstance(guards, Mapping) else guards(entry.harness)
    skipped = _skip_reason(role, facts, shares.get(entry.harness)) or ("same-family" if same_family else None)
    return Draw(
        role=role,
        harness=entry.harness,
        seed=seed,
        draw=value,
        share=entry.share,
        chance=chances[entry.harness],
        picked=landed and skipped is None,
        skipped_reason=skipped,
        hardness=(
            Hardness(ticket.risk, ticket.plan_first, len(set(ticket.touches)), ticket.ticket_type, ticket.weight)
            if role == "build"
            else None
        ),
        model=next((c.model for c in pool if c.harness == entry.harness), None),
        shares_version="defaults" if table.version is None else table.version,
        off=off,
        shares_defaults=table.shares_defaults,
        landed=landed,
    )


def _land(
    entries: Sequence[BuildShare | ReviewShare], chances: Mapping[str, float], value: float
) -> tuple[BuildShare | ReviewShare, bool]:
    """The entry whose cumulative interval holds `value`, or the last entry and False on a miss."""
    edge = 0.0
    for entry in entries:
        edge += chances[entry.harness]
        if value < edge:
            return entry, True
    return entries[-1], False


Difficulty = Literal["hard", "any", "easy"]


@dataclass(frozen=True)
class BuildShare:
    harness: str
    share: float
    difficulty: Difficulty = "any"


@dataclass(frozen=True)
class ReviewShare:
    harness: str
    share: float


RoleShare = ReviewShare


@dataclass(frozen=True)
class ShareTable:
    build: tuple[BuildShare, ...] = ()
    review: tuple[ReviewShare, ...] = ()
    build_off: frozenset[str] = frozenset()
    review_off: frozenset[str] = frozenset()
    version: int | None = None
    shares_defaults: bool = False
    plan: tuple[RoleShare, ...] = ()
    orchestrate: tuple[RoleShare, ...] = ()
    qa: tuple[RoleShare, ...] = ()
    plan_off: frozenset[str] = frozenset()
    orchestrate_off: frozenset[str] = frozenset()
    qa_off: frozenset[str] = frozenset()

    @property
    def has_share_override(self) -> bool:
        return self.version is not None and not self.shares_defaults

    def entries_for(self, role: DrawRole) -> tuple[BuildShare | RoleShare, ...]:
        return getattr(self, role)

    def off_for(self, role: DrawRole) -> frozenset[str]:
        return getattr(self, f"{role}_off")

    def has_role_shares(self, role: DrawRole) -> bool:
        return self.has_share_override and (bool(self.entries_for(role)) or bool(self.off_for(role)))


def defaults_table(config: RoutingConfig) -> ShareTable:
    return ShareTable(
        build=tuple(BuildShare(h, s.build, "hard") for h, s in config.shares.items() if s.build > 0),
        review=tuple(ReviewShare(h, s.review) for h, s in config.shares.items() if s.review > 0),
    )


def build_chances(table: ShareTable, ticket: TicketFacts, pool: Collection[str]) -> dict[str, float]:
    entries = table.build
    if table.has_share_override:
        entries = tuple(e for e in entries if e.harness in pool)
        total = sum(e.share for e in entries)
        if total > 0:
            entries = tuple(replace(e, share=e.share / total) for e in entries)
    leaning = {
        e.harness: (
            e.share * ticket.weight / REFERENCE_MEAN_WEIGHT
            if e.difficulty == "hard"
            else e.share * (2.5 - ticket.weight) / REFERENCE_MEAN_WEIGHT
        )
        for e in entries
        if e.difficulty != "any"
    }
    leaning_total = sum(leaning.values())
    spread = [e for e in entries if e.difficulty == "any"]
    if leaning_total > 1:
        leaning = {h: c / leaning_total for h, c in leaning.items()}
        rest = {e.harness: 0.0 for e in spread}
    else:
        list_order_share = max(0.0, 1 - sum(e.share for e in entries)) if not table.has_share_override else 0.0
        denominator = sum(e.share for e in spread) + list_order_share
        rest = {e.harness: (1 - leaning_total) * e.share / denominator if denominator > 0 else 0.0 for e in spread}
    return {e.harness: leaning[e.harness] if e.difficulty != "any" else rest[e.harness] for e in entries}


def _pool_families(pool: Collection[Candidate]) -> Callable[[str], str | None]:
    families = {c.harness: family_for(c.harness, c.model)[0] for c in pool}
    return lambda harness: families[harness] if harness in families else family_for(harness, None)[0]


def review_chances(
    table: ShareTable,
    build_chances: Mapping[str, float],
    builder_family: str | None,
    build_pool: Collection[Candidate],
    review_pool: Collection[Candidate],
) -> dict[str, float]:
    build_family = _pool_families(build_pool)
    review_family = _pool_families(review_pool)
    chances = {}
    for entry in table.review:
        family = review_family(entry.harness)
        if builder_family is not None and family == builder_family:
            chances[entry.harness] = 0.0
            continue
        taken = (
            sum(c for h, c in build_chances.items() if build_family(h) == family) if family is not None else 0.0
        )
        if taken >= 1:
            chances[entry.harness] = 1.0 if entry.share > 0 else 0.0
        else:
            chances[entry.harness] = min(1.0, entry.share / (1 - taken))
    total = sum(chances.values())
    return {h: c / total for h, c in chances.items()} if total > 1 else chances


def role_chances(table: ShareTable, role: DrawRole, pool: Collection[str]) -> dict[str, float]:
    entries = table.entries_for(role)
    if table.has_share_override:
        entries = tuple(e for e in entries if e.harness in pool)
        total = sum(e.share for e in entries)
        if total > 0:
            return {e.harness: e.share / total for e in entries}
        return {e.harness: 0.0 for e in entries}
    return {e.harness: e.share for e in entries}


@dataclass(frozen=True)
class Sample:
    build: Draw | None = None
    review: Draw | None = None


def _draw_json(d: Draw) -> dict:
    entry = {
        "role": d.role,
        "harness": d.harness,
        "seed": d.seed,
        "draw": d.draw,
        "share": d.share,
        "chance": d.chance,
        "picked": d.picked,
        "skipped_reason": d.skipped_reason,
        "model": d.model,
        "shares_version": d.shares_version,
        "off": sorted(d.off),
    }
    if d.shares_defaults:
        entry["shares_defaults"] = True
    if d.landed is not None:
        entry["landed"] = d.landed
    if d.hardness is not None:
        h = d.hardness
        entry["hardness"] = {
            "risk": h.risk,
            "plan_first": h.plan_first,
            "touches": h.touches,
            "type": h.ticket_type,
            "weight": h.weight,
        }
    return entry


def sample_json(sample: Sample) -> dict:
    pairs = (("build", sample.build), ("review", sample.review))
    return {role: _draw_json(d) for role, d in pairs if d is not None}


def _number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _optional_str(value: object) -> bool:
    return value is None or isinstance(value, str)


_SKIP_REASONS = frozenset(get_args(SkipReason))
_DRAW_FIELDS: Mapping[str, Callable[[object], bool]] = MappingProxyType({
    "harness": lambda v: isinstance(v, str),
    "seed": lambda v: isinstance(v, str),
    "draw": _number,
    "share": _number,
    "chance": _number,
    "picked": lambda v: isinstance(v, bool),
    "skipped_reason": lambda v: v is None or (isinstance(v, str) and v in _SKIP_REASONS),
})
_ADDED_DRAW_FIELDS: Mapping[str, Callable[[object], bool]] = MappingProxyType({
    "model": _optional_str,
    "shares_version": lambda v: v == "defaults" or (isinstance(v, int) and not isinstance(v, bool) and v >= 1),
    "shares_defaults": lambda v: v is True,
    "off": lambda v: isinstance(v, list) and all(isinstance(h, str) and h for h in v),
    "landed": lambda v: isinstance(v, bool),
})
_HARDNESS_FIELDS: Mapping[str, Callable[[object], bool]] = MappingProxyType({
    "risk": _optional_str,
    "plan_first": lambda v: isinstance(v, bool),
    "touches": lambda v: isinstance(v, int) and not isinstance(v, bool) and v >= 0,
    "type": _optional_str,
    "weight": _number,
})


def _fields_ok(raw: object, fields: Mapping[str, Callable[[object], bool]]) -> bool:
    return isinstance(raw, dict) and all(key in raw and ok(raw[key]) for key, ok in fields.items())


def _parse_draw(role: DrawRole, raw: object) -> Draw | None:
    if not _fields_ok(raw, _DRAW_FIELDS) or raw.get("role") != role:
        return None
    hardness = None
    if role == "build":
        h = raw.get("hardness")
        if not _fields_ok(h, _HARDNESS_FIELDS):
            return None
        hardness = Hardness(h["risk"], h["plan_first"], h["touches"], h["type"], float(h["weight"]))
    added = {key: raw[key] for key in _ADDED_DRAW_FIELDS if key in raw}
    if not all(_ADDED_DRAW_FIELDS[key](value) for key, value in added.items()):
        return None
    if "off" in added:
        added["off"] = frozenset(added["off"])
    return Draw(
        role=role,
        harness=raw["harness"],
        seed=raw["seed"],
        draw=float(raw["draw"]),
        share=float(raw["share"]),
        chance=float(raw["chance"]),
        picked=raw["picked"],
        skipped_reason=raw["skipped_reason"],
        hardness=hardness,
        **added,
    )


def parse_sample(raw: object) -> Sample | None:
    """The stored sample record, or None when it is malformed."""
    if not isinstance(raw, dict) or not raw or set(raw) - {"build", "review"}:
        return None
    draws = {role: _parse_draw(role, entry) for role, entry in raw.items()}
    if any(d is None for d in draws.values()):
        return None
    return Sample(**draws)


def resolve_pair(
    *,
    routing: RoutingConfig | None = None,
    factory: FactoryConfig | None = None,
    ticket_type: str | None = None,
    budget: str | None = None,
    built_by: tuple[str, str | None] | None = None,
    refused_harnesses: Collection[str] = (),
    unavailable_harnesses: Collection[str] = (),
) -> tuple[ResolvedSlot, ResolvedSlot]:
    """Resolve both builder and cross-family reviewer slots together."""
    if built_by is not None:
        b_harness, b_model = built_by
        b_fam, _ = family_for(b_harness, b_model)
        if b_fam is None:
            raise RoutingError(f"built_by family not established for {b_harness!r}")
        builder = ResolvedSlot(
            role=build_role_for_ticket_type(ticket_type),
            harness=b_harness,
            model=b_model,
            effort=None,
            family=b_fam,
            budget=budget or (routing.budget if routing is not None else "medium"),
            source="built-by",
        )
    else:
        builder = resolve_slot(
            build_role_for_ticket_type(ticket_type),
            routing=routing,
            factory=factory,
            budget=budget,
            refused_harnesses=refused_harnesses,
            unavailable_harnesses=unavailable_harnesses,
        )
    reviewer = resolve_slot(
        "review",
        routing=routing,
        factory=factory,
        budget=budget,
        built_by=(builder.harness, builder.model),
        refused_harnesses=refused_harnesses,
        unavailable_harnesses=unavailable_harnesses,
    )
    return builder, reviewer


_CODEX_EFFORT_KEY = "model_reasoning_effort"
EFFORT_FLAG_HARNESSES: frozenset[str] = frozenset({"claude", "codex"})


def _without_option(
    argv: Sequence[str], names: Collection[str], value_prefix: str = ""
) -> list[str]:
    end = argv.index("--") if "--" in argv else len(argv)
    kept = list(argv[:1])
    idx = 1
    while idx < end:
        arg = argv[idx]
        if arg in names and (idx + 1 == end or argv[idx + 1].startswith(value_prefix)):
            idx = min(idx + 2, end)
            continue
        if not any(arg.startswith(f"{name}={value_prefix}") for name in names):
            kept.append(arg)
        idx += 1
    return [*kept, *argv[end:]]


# Options whose value is the prompt, so `<option> -` stays one pair (agy's
# -p/--print/--prompt each take the prompt as their value).
_PROMPT_OPTIONS: Mapping[str, frozenset[str]] = MappingProxyType(
    {"gemini": frozenset({"-p", "--print", "--prompt"})}
)
_EFFORT_OPTION_HARNESSES = EFFORT_OPTION_HARNESSES
_GEMINI_MODELS_WITHOUT_EFFORT = GEMINI_MODELS_WITHOUT_EFFORT


def _insert_index(argv: Sequence[str], harness: str) -> int:
    if "--" in argv:
        return argv.index("--")
    if len(argv) >= 2 and argv[-1] == "-":
        if len(argv) >= 3 and argv[-2] in _PROMPT_OPTIONS.get(harness, frozenset()):
            return len(argv) - 2
        return len(argv) - 1
    return len(argv)


def apply_argv_flags(
    command: Sequence[str],
    *,
    harness: str,
    model: str | None,
    effort: str | None,
) -> list[str]:
    """Return `command` with validated `--model` and effort flags.

    A routed flag replaces the same flag pinned before `--`. Never mutates
    `command`. Inserts before `--` or a trailing `-` stdin marker. Rejects
    any model or effort value outside the strict token allowlist so
    untrusted text can never reach argv.
    """
    argv = list(command)
    if not argv:
        return argv
    extra: list[str] = []
    if model is not None:
        if not isinstance(model, str) or _MODEL_TOKEN.fullmatch(model) is None:
            raise RoutingError(f"invalid model token {model!r}")
        argv = _without_option(argv, ("--model", "-m"))
        extra.extend(["--model", model])
    if effort is not None:
        if not isinstance(effort, str) or effort not in EFFORTS:
            raise RoutingError(f"invalid effort level {effort!r}")
    if harness == "gemini" and (model or "").lower() in _GEMINI_MODELS_WITHOUT_EFFORT:
        argv = _without_option(argv, ("--effort",))
    elif effort is not None:
        if harness in _EFFORT_OPTION_HARNESSES:
            argv = _without_option(argv, ("--effort",))
            extra.extend(["--effort", effort])
        elif harness == "codex":
            argv = _without_option(argv, ("-c", "--config"), f"{_CODEX_EFFORT_KEY}=")
            extra.extend(["-c", f"{_CODEX_EFFORT_KEY}={effort}"])
    if not extra:
        return argv
    idx = _insert_index(argv, harness)
    return [*argv[:idx], *extra, *argv[idx:]]


def routing_reaches(command: Sequence[str], harness: str) -> bool:
    """Whether routed flags reach `command`: only the harness's own binary or its known wrapper takes them."""
    return bool(command) and harnesses.takes_harness_flags(harness, Path(command[0]).name)


def launched_argv(command: Sequence[str], *, harness: str, model: str | None, effort: str | None) -> list[str]:
    """What `orch job run` launches for a routed job.

    `command` with the routed flags when `routing_reaches` it, else `command` unchanged,
    so no flag is injected into a shell or test wrapper.
    """
    if not routing_reaches(command, harness):
        return list(command)
    return apply_argv_flags(command, harness=harness, model=model, effort=effort)


def routing_argv_for_detail(
    command: Sequence[str],
    *,
    harness: str,
    detail: str | None,
) -> list[str]:
    """Apply validated routing model/effort from a queued job's detail JSON, if present."""
    if not detail:
        return list(command)
    try:
        parsed = json.loads(detail)
    except ValueError:
        return list(command)
    if not isinstance(parsed, dict):
        return list(command)
    routing = parsed.get("routing")
    if not isinstance(routing, dict):
        return list(command)
    model, effort = routed_slot(
        routing, action=parsed.get("action"), harness=harness, plan_mode=parsed.get("plan_mode")
    )
    if model is None and effort is None:
        return list(command)
    return launched_argv(
        command,
        harness=harness,
        model=model if isinstance(model, str) else None,
        effort=effort if isinstance(effort, str) else None,
    )
