from __future__ import annotations

import hashlib
import json
import math
import shutil
import sqlite3
import tempfile
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType

from lib import eval_lane_health
from lib.eval_report import QA_PAIR_EXCLUSIONS, QA_RESULTS, QA_SCOPES
from lib.factory_md import QA_RUNNERS
from lib.job_detail import MARKER as SPILLED_MARKER, as_object
from lib.redact import redact

MATCHED_PAIR_EXCLUSIONS = (
    *QA_PAIR_EXCLUSIONS,
    "empty-scenarios",
    "unverifiable-legacy-case",
    "missing-grading-rules",
    "mismatched-scenario-definition",
    "mismatched-grading-rules",
)
_CASE_DETAIL_KEYS = frozenset({"scenarios", "live"})
_GRADING_DETAIL_KEYS = frozenset({
    "grading_rules",
    "scope",
    "regression",
    "new",
    "require_clean_audit",
    "exploration_policy",
    "exploration",
})


@dataclass(frozen=True)
class FrozenAttempt:
    kind: str
    runner: str
    attempt: int
    state: str
    launch_observed: bool
    accepted: bool | None


@dataclass(frozen=True)
class FrozenJob:
    job_ref: int
    project: int
    pr_cluster: int
    scope: str
    assigned: str
    assignment_source: str
    served: str
    head_served: str
    base_served: str
    fallback: bool
    state: str
    result: str | None
    superseded: bool | None
    attempts: tuple[FrozenAttempt, ...]


@dataclass(frozen=True)
class FrozenExport:
    until: str
    limit: int
    jobs: tuple[FrozenJob, ...]
    zero_lane_jobs: int
    assigned: dict[str, int]
    served: dict[str, int]
    transitions: dict[str, dict[str, int]]
    attempts: dict[str, int]
    lane_health: tuple[dict, ...]
    reconciled: bool


def _latest(rows, cutoff: float, limit: int, shootouts: set[str]) -> list[dict]:
    projects = defaultdict(list)
    for row in rows:
        if row["action"] == "qa":
            projects[row["repo"].lower()].append(dict(row))
    selected = []
    for _, jobs in sorted(projects.items()):
        next_primary = {}
        count = 0
        for job in sorted(jobs, key=lambda j: (j["created_at"], j["id"]), reverse=True):
            key = job.get("ticket_id"), job.get("head")
            job["replacement_at"] = next_primary.get(key)
            if job["id"] not in shootouts and job.get("head") is not None:
                next_primary[key] = job["created_at"]
            if job["created_at"] <= cutoff:
                selected.append(job)
                count += 1
                if count == limit:
                    break
    return selected


def _read_db(uri: str, cutoff: float, limit: int):
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only = ON")
        headers = db.execute("SELECT id, repo, ticket_id, head, action, created_at FROM jobs WHERE action = 'qa'")
        shootouts = {row[0] for row in db.execute("SELECT job_id FROM qa_runs WHERE arm = 'shootout'")}
        selected = _latest(headers, cutoff, limit, shootouts)
        ids = json.dumps([row["id"] for row in selected])

        def rows(fields, table, key):
            query = f"SELECT {fields} FROM {table} WHERE {key} IN (SELECT value FROM json_each(?))"
            return [dict(row) for row in db.execute(query, (ids,))]

        jobs = rows("id, state, finished_at, detail", "jobs", "id")
        by_id = {job["id"]: job for job in jobs}
        runs = rows("job_id, head, round, scope, runner, state, result, reason, started_at, finished_at",
                    "qa_runs", "job_id")
        lanes = rows("job_id, lane_id, kind, slice, runner, attempt, state, reason, "
                     "started_at, finished_at, launch_called_at, agent_id",
                     "qa_lanes", "job_id")
        return [row | by_id[row["id"]] for row in selected], runs, lanes


def _snapshot(path: Path, cutoff: float, limit: int):
    source = path.resolve(strict=True)
    wal = Path(f"{source}-wal")
    journal = Path(f"{source}-journal")
    if not wal.exists() and not journal.exists():
        return _read_db(f"{source.as_uri()}?mode=ro&immutable=1", cutoff, limit)
    with tempfile.TemporaryDirectory(prefix="qa-provider-") as tmp:
        copy = Path(tmp) / source.name
        shutil.copyfile(source, copy)
        for sidecar in (wal, journal):
            if sidecar.exists():
                shutil.copyfile(sidecar, Path(tmp) / sidecar.name)
        uri = copy.as_uri() if journal.exists() else f"{copy.as_uri()}?mode=ro"
        return _read_db(uri, cutoff, limit)


def _runner(name: object) -> str:
    return name if name in QA_RUNNERS else "unknown"


def _assignment(detail: dict, run: dict) -> tuple[str, str]:
    decision = detail.get("assignment")
    if decision is None:
        return _runner(detail.get("runner") or run.get("runner")), "legacy-unallocated"
    selected = decision.get("selected") if isinstance(decision, dict) else None
    if not isinstance(selected, dict):
        return "unknown", "unknown"
    return _runner(selected.get("runner")), "allocation"


def _finished(row: dict, cutoff: float) -> bool:
    finish = row.get("finished_at")
    return finish is not None and finish <= cutoff


def _status(job: dict, run: dict, cutoff: float) -> tuple[str, str | None]:
    if _finished(run, cutoff):
        if run["state"] in ("reported", "cancelled") and run.get("result") in QA_RESULTS:
            return "reported", run["result"]
        if run["state"] == "cancelled":
            return "cancelled", None
        return "unreported", None
    if run.get("finished_at") is None and run.get("result") in QA_RESULTS:
        return "unknown", None
    if run.get("finished_at") is not None or not _finished(job, cutoff):
        return "open", None
    return ("cancelled" if job["state"] == "cancelled" else "unreported"), None


def _replaced(job: dict, run: dict, cutoff: float) -> bool | None:
    if run.get("state") != "cancelled":
        return False
    reason = (run.get("reason") or "").partition(":")[0]
    if run.get("result") not in QA_RESULTS and reason not in ("env-retry", "resumed-qa", "rerun-qa"):
        return False
    finish = run.get("finished_at")
    if finish is not None and finish > cutoff:
        return False
    replacement = job["replacement_at"]
    if finish is None or replacement is None or replacement < finish:
        return None
    return replacement <= cutoff


def _has_acceptance(lane: dict) -> bool:
    agent = lane.get("agent_id")
    called = lane.get("launch_called_at")
    return bool(isinstance(agent, str) and agent.strip() and (called is None or called <= lane["started_at"]))


def _lane_at(lane: dict, cutoff: float) -> dict | None:
    start = lane["started_at"]
    called = lane.get("launch_called_at")
    if not math.isfinite(start) or (called is not None and not math.isfinite(called)):
        raise ValueError("invalid lane start")
    if start > cutoff:
        if called is None or called > cutoff:
            return None
        return lane | {"state": "launching", "started_at": called, "finished_at": None, "agent_id": None}
    if lane.get("finished_at") is not None and lane["finished_at"] > cutoff:
        state = "unknown" if called is None else "launching"
        if _has_acceptance(lane):
            state = "running"
        return lane | {"state": state, "finished_at": None}
    return lane


def _observation(lane: dict, repo: str, pr: int, head: str | None, cutoff: float) -> dict:
    if lane["kind"] not in ("head", "regression", "base-check"):
        raise ValueError("invalid lane kind")
    finish = lane.get("finished_at")
    state = lane["state"]
    active = state in ("running", "launching", "pending")
    if not active and (finish is None or finish < lane["started_at"]):
        state = "unknown"
    return {
        "repo": repo, "pr": pr, "head": head, "lane_id": lane["lane_id"],
        "kind": lane["kind"], "slice": lane["slice"], "runner": _runner(lane["runner"]),
        "started_at": lane["started_at"], "finished_at": finish, "at": cutoff if active else finish,
        "state": state, "reason": None if active else lane.get("reason"),
    }


def _attempt(obs: dict, lane: dict, cutoff: float) -> FrozenAttempt:
    number = lane["attempt"]
    if type(number) is not int or number not in (1, 2):
        raise ValueError("invalid lane attempt")
    states = ("pending", "launching", "running", "reported", "cancelled", "dropped", "gap", "timed-out")
    state = obs["state"] if obs["state"] in states else "unknown"
    called = lane.get("launch_called_at")
    launch_observed = called is not None and called <= cutoff
    accepted = None
    refused = state == "gap" and (obs["reason"] or "").partition(":")[0] == "launch-failed"
    if state in ("pending", "launching") or refused:
        accepted = False
    elif state != "unknown" and _has_acceptance(lane):
        accepted = True
    return FrozenAttempt(obs["kind"], obs["runner"], number, state, launch_observed, accepted)


def _served(attempts: list[FrozenAttempt], reported: bool = False) -> str:
    providers = {a.runner for a in attempts if a.accepted}
    if len(providers - {"unknown"}) > 1:
        return "mixed"
    if (reported and not attempts) or any(a.accepted is None and a.runner not in providers for a in attempts):
        return "unknown"
    if "unknown" in providers:
        return "unknown"
    return next(iter(providers), "unserved")


def _census(observations: dict, projects: dict, until: datetime) -> tuple[dict, ...]:
    groups = []
    for repo, rows in observations.items():
        health = eval_lane_health.build(
            rows, repo=repo, since=datetime.min.replace(tzinfo=timezone.utc),
            until=until + timedelta(microseconds=1),
        )
        expected = Counter((row["runner"], row["kind"]) for row in rows)
        if {key: tally.attempts for key, tally in health.groups.items()} != expected:
            raise ValueError("physical attempts do not reconcile with lane health")
        for (runner, kind), tally in sorted(health.groups.items()):
            groups.append({"project": projects[repo], "runner": runner, "kind": kind, **asdict(tally)})
    return tuple(groups)


def _index_runs(runs: list[dict], cutoff: float) -> dict[str, dict]:
    by_job = {}
    for run in runs:
        if run["started_at"] <= cutoff:
            if run["job_id"] in by_job:
                raise ValueError("ambiguous QA run")
            by_job[run["job_id"]] = run
    return by_job


def _freeze(jobs: list[dict], runs: list[dict], lanes: list[dict], until: datetime, limit: int) -> FrozenExport:
    cutoff = until.timestamp()
    by_job = _index_runs(runs, cutoff)
    attempts = defaultdict(list)
    for row in lanes:
        lane = _lane_at(row, cutoff)
        if lane is not None:
            attempts[lane["job_id"]].append(lane)

    projects, clusters = {}, {}
    heads = defaultdict(set)
    rounds = defaultdict(int)
    observations = defaultdict(list)
    transitions = defaultdict(Counter)
    frozen = []
    for ref, job in enumerate(jobs, 1):
        repo = job["repo"].lower()
        project = projects.setdefault(repo, len(projects) + 1)
        run = by_job.get(job["id"], {})
        detail = job.get("detail")
        if not isinstance(detail, dict):
            detail = as_object(detail) or {}
        key = (repo, detail.get("pr_number") or job["ticket_id"])
        cluster = clusters.setdefault(key, len(clusters) + 1)
        head = job.get("head") or detail.get("head") or run.get("head")
        if head is not None:
            heads[cluster].add(head)
        review_round = run.get("round")
        if review_round is not None:
            rounds[cluster] = max(rounds[cluster], review_round)
        superseded = (
            (_finished(run, cutoff) and (run["state"] == "stale" or run.get("reason") == "new-head"))
            or (head is not None and len(heads[cluster]) > 1)
            or (review_round is not None and rounds[cluster] > review_round)
            or _replaced(job, run, cutoff)
        )
        state, result = _status(job, run, cutoff)

        physical = []
        for lane in sorted(attempts[job["id"]], key=lambda l: (l["started_at"], l["lane_id"])):
            obs = _observation(lane, repo, cluster, head, cutoff)
            observations[repo].append(obs)
            physical.append(_attempt(obs, lane, cutoff))
        assigned, source = _assignment(detail, run)
        served = _served(physical, state == "reported")
        fallback = assigned != "unknown" and any(a.accepted and a.runner not in (assigned, "unknown") for a in physical)
        transitions[assigned][served] += 1
        scope = detail.get("scope", run.get("scope"))
        frozen.append(FrozenJob(
            job_ref=ref, project=project, pr_cluster=cluster,
            scope=scope if scope in (*QA_SCOPES, "none") else "unknown",
            assigned=assigned, assignment_source=source, served=served, fallback=fallback,
            head_served=_served([a for a in physical if a.kind == "head"], state == "reported"),
            base_served=_served([a for a in physical if a.kind != "head"]),
            state=state, result=result, superseded=superseded, attempts=tuple(physical),
        ))

    groups = _census(observations, projects, until)
    totals = {"head": 0, "base": 0}
    for group in groups:
        totals["head" if group["kind"] == "head" else "base"] += group["attempts"]
    assigned_counts = Counter(j.assigned for j in frozen)
    served_counts = Counter(j.served for j in frozen)
    return FrozenExport(
        until=until.isoformat().replace("+00:00", "Z"), limit=limit, jobs=tuple(frozen),
        zero_lane_jobs=sum(not j.attempts for j in frozen),
        assigned=dict(assigned_counts),
        served=dict(served_counts),
        transitions={k: dict(v) for k, v in transitions.items()},
        attempts=totals, lane_health=groups,
        reconciled=(
            len(frozen) == len(jobs)
            and sum(totals.values()) == sum(len(rows) for rows in attempts.values())
            and assigned_counts == {runner: sum(counts.values()) for runner, counts in transitions.items()}
            and served_counts == sum(transitions.values(), Counter())
        ),
    )


def export(*, until: datetime, limit: int, db: Path | None = None, fixture: Path | None = None) -> FrozenExport:
    if until.utcoffset() != timedelta(0) or type(limit) is not int or limit < 1:
        raise ValueError("expected a UTC cutoff and a positive limit")
    if db is not None and fixture is None:
        jobs, runs, lanes = _snapshot(db, until.timestamp(), limit)
    elif fixture is not None and db is None:
        data = json.loads(fixture.read_text(encoding="utf-8"))
        shootouts = {r.get("job_id") for r in data.get("qa_runs", []) if r.get("arm") == "shootout"}
        jobs = _latest(data["jobs"], until.timestamp(), limit, shootouts)
        ids = {job["id"] for job in jobs}
        if len(ids) != len(jobs):
            raise ValueError("duplicate QA job")
        runs = [r for r in data.get("qa_runs", []) if r.get("job_id") in ids]
        lanes = [l for l in data.get("qa_lanes", []) if l["job_id"] in ids]
    else:
        raise ValueError("expected exactly one snapshot")
    return _freeze(jobs, runs, lanes, until, limit)


def render(report: FrozenExport) -> str:
    output = json.dumps(asdict(report), sort_keys=True, allow_nan=False)
    if redact(output) != output:
        raise ValueError("unsafe export")
    return output


def _nonempty_str(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value.strip()


def _optional_str(value: object, field: str) -> str | None:
    if value is None:
        return None
    return _nonempty_str(value, field)


def _string_set_tuple(value: object, field: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError(f"{field} must be a sequence of nonempty strings")
    items = [_nonempty_str(item, field) for item in value]
    return tuple(sorted(dict.fromkeys(items)))


def _freeze_json(value: object) -> object:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite float in canonical payload")
        return value
    if isinstance(value, Mapping):
        frozen = {}
        for key, item in sorted(value.items(), key=lambda pair: str(pair[0])):
            if not isinstance(key, str):
                raise ValueError("mapping keys must be strings")
            frozen[key] = _freeze_json(item)
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json(item) for item in value)
    raise ValueError("unsupported value in canonical payload")


def _unfreeze_json(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _unfreeze_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_unfreeze_json(item) for item in value]
    return value


def _canonical_json(payload: object) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _canonical_digest(payload: object) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _normalize_exploration_policy(policy: object) -> Mapping[str, object] | str | None:
    if policy is None:
        return None
    if isinstance(policy, str):
        return _nonempty_str(policy, "exploration_policy")
    if isinstance(policy, Mapping):
        normalized = dict(policy)
        scenarios = normalized.get("scenarios")
        if isinstance(scenarios, (list, tuple)) and all(
            isinstance(item, str) and item.strip() for item in scenarios
        ):
            normalized["scenarios"] = sorted(dict.fromkeys(item.strip() for item in scenarios))
        frozen = _freeze_json(normalized)
        assert isinstance(frozen, Mapping)
        return frozen
    raise ValueError("exploration_policy must be a mapping, nonempty string, or None")


def _policies_equal(
    left: Mapping[str, object] | str | None,
    right: Mapping[str, object] | str | None,
) -> bool:
    return _canonical_json(_unfreeze_json(left)) == _canonical_json(_unfreeze_json(right))


def _extract_exploration_policy(
    mapping: Mapping[str, object],
) -> tuple[bool, Mapping[str, object] | str | None]:
    has_policy = "exploration_policy" in mapping
    has_exploration = "exploration" in mapping
    if not has_policy and not has_exploration:
        return False, None
    if has_policy and has_exploration:
        policy = _normalize_exploration_policy(mapping["exploration_policy"])
        exploration = _normalize_exploration_policy(mapping["exploration"])
        if not _policies_equal(policy, exploration):
            raise ValueError("conflicting exploration_policy and exploration")
        return True, policy
    raw = mapping["exploration_policy"] if has_policy else mapping["exploration"]
    return True, _normalize_exploration_policy(raw)


@dataclass(frozen=True)
class ImmutableScenarioCase:
    id: str
    criterion: str
    steps: str
    passes: str
    pack: str | None = None
    saves: tuple[str, ...] = ()
    target: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", _nonempty_str(self.id, "id"))
        object.__setattr__(self, "criterion", _nonempty_str(self.criterion, "criterion"))
        object.__setattr__(self, "steps", _nonempty_str(self.steps, "steps"))
        object.__setattr__(self, "passes", _nonempty_str(self.passes, "passes"))
        object.__setattr__(self, "pack", _optional_str(self.pack, "pack"))
        object.__setattr__(self, "saves", _string_set_tuple(self.saves, "saves"))
        if self.target is not None:
            if not isinstance(self.target, Mapping):
                raise ValueError("target must be a mapping or None")
            object.__setattr__(self, "target", _freeze_json(self.target))

    @classmethod
    def from_dict(cls, raw: object) -> ImmutableScenarioCase:
        if not isinstance(raw, Mapping):
            raise ValueError("scenario case must be a mapping")
        for key in ("id", "criterion", "steps", "passes", "saves"):
            if key not in raw:
                raise ValueError(f"missing required scenario field: {key}")
        target = raw.get("target")
        if target is not None and not isinstance(target, Mapping):
            raise ValueError("target must be a mapping or None")
        return cls(
            id=_nonempty_str(raw["id"], "id"),
            criterion=_nonempty_str(raw["criterion"], "criterion"),
            steps=_nonempty_str(raw["steps"], "steps"),
            passes=_nonempty_str(raw["passes"], "passes"),
            pack=_optional_str(raw.get("pack"), "pack"),
            saves=_string_set_tuple(raw["saves"], "saves"),
            target=target,
        )

    def canonical_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "criterion": self.criterion,
            "steps": self.steps,
            "passes": self.passes,
            "pack": self.pack,
            "saves": list(self.saves),
            "target": _unfreeze_json(self.target),
        }

    def fingerprint(self) -> str:
        return _canonical_digest(self.canonical_payload())

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ImmutableScenarioCase):
            return NotImplemented
        return _canonical_json(self.canonical_payload()) == _canonical_json(other.canonical_payload())

    def __hash__(self) -> int:
        return hash(self.fingerprint())


@dataclass(frozen=True)
class GradingRules:
    scope: str
    regression: tuple[str, ...] = ()
    new: tuple[str, ...] = ()
    require_clean_audit: bool = True
    exploration_policy: Mapping[str, object] | str | None = None

    def __post_init__(self) -> None:
        scope = _nonempty_str(self.scope, "scope")
        if scope not in QA_SCOPES:
            raise ValueError("scope must be a comparable QA scope")
        regression = _string_set_tuple(self.regression, "regression")
        new = _string_set_tuple(self.new, "new")
        if set(regression) & set(new):
            raise ValueError("regression and new scenarios must be disjoint")
        if type(self.require_clean_audit) is not bool:
            raise ValueError("require_clean_audit must be a bool")
        frozen_policy = _normalize_exploration_policy(self.exploration_policy)
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "regression", regression)
        object.__setattr__(self, "new", new)
        object.__setattr__(self, "exploration_policy", frozen_policy)

    @classmethod
    def from_dict(cls, raw: object) -> GradingRules:
        if not isinstance(raw, Mapping):
            raise ValueError("grading rules must be a mapping")
        for key in ("scope", "regression", "new", "require_clean_audit"):
            if key not in raw:
                raise ValueError(f"missing required grading rule field: {key}")
        require_clean_audit = raw["require_clean_audit"]
        if type(require_clean_audit) is not bool:
            raise ValueError("require_clean_audit must be a bool")
        _, exploration_policy = _extract_exploration_policy(raw)
        return cls(
            scope=_nonempty_str(raw["scope"], "scope"),
            regression=_string_set_tuple(raw["regression"], "regression"),
            new=_string_set_tuple(raw["new"], "new"),
            require_clean_audit=require_clean_audit,
            exploration_policy=exploration_policy,
        )

    def canonical_payload(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "regression": list(self.regression),
            "new": list(self.new),
            "require_clean_audit": self.require_clean_audit,
            "exploration_policy": _unfreeze_json(self.exploration_policy),
        }

    def fingerprint(self) -> str:
        return _canonical_digest(self.canonical_payload())

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, GradingRules):
            return NotImplemented
        return _canonical_json(self.canonical_payload()) == _canonical_json(other.canonical_payload())

    def __hash__(self) -> int:
        return hash(self.fingerprint())


def scenario_bundle_hash(cases: Sequence[ImmutableScenarioCase]) -> str:
    if isinstance(cases, (str, bytes)) or not isinstance(cases, Sequence) or not cases:
        raise ValueError("scenario bundle must be nonempty")
    seen: set[str] = set()
    canonical: list[tuple[str, dict[str, object]]] = []
    for case in cases:
        if not isinstance(case, ImmutableScenarioCase):
            raise ValueError("scenario bundle requires ImmutableScenarioCase entries")
        if case.id in seen:
            raise ValueError(f"duplicate scenario id: {case.id}")
        seen.add(case.id)
        canonical.append((case.id, case.canonical_payload()))
    canonical.sort(key=lambda item: item[0])
    return _canonical_digest([item[1] for item in canonical])


def grading_rules_hash(rules: GradingRules) -> str:
    if not isinstance(rules, GradingRules):
        raise ValueError("expected GradingRules")
    return rules.fingerprint()


@dataclass(frozen=True)
class MatchCandidate:
    repo: str | None
    ticket_id: str | None
    head: str | None
    runner: str | None
    arm: str | None
    round: int | None
    attempt: int | None
    result: str | None
    state: str = "reported"
    base_commit: str | None = None
    scenario_ids: tuple[str, ...] | None = None
    cases: tuple[ImmutableScenarioCase, ...] | None = None
    grading_rules: GradingRules | None = None
    case_proof_error: str | None = None
    grading_proof_error: str | None = None
    truth_result: str | None = None
    ruling: str | None = None
    ruled_by: str | None = None


@dataclass(frozen=True)
class MatchVerification:
    matched: bool
    reason: str | None
    case_bundle_hash: str | None
    grading_rules_hash: str | None
    primary_verifiable: bool
    shootout_verifiable: bool


@dataclass(frozen=True)
class MatchedPair:
    repo: str
    ticket_id: str
    head: str
    base_commit: str | None
    round: int
    attempt: int
    case_bundle_hash: str
    grading_rules_hash: str
    primary_runner: str
    primary_result: str
    shootout_runner: str
    shootout_result: str
    agreed: bool
    truth_result: str | None = None


@dataclass(frozen=True)
class MatchedAccuracy:
    correct: int
    scored: int
    accuracy: float | None


@dataclass(frozen=True)
class MatchedComparison:
    coverage_runs: int
    coverage_by_runner: dict[str, int]
    verifiable_runs: int
    unverifiable_runs: int
    unverifiable_by_runner: dict[str, int]
    comparable_pairs: int
    agreed_pairs: int
    disagreed_pairs: int
    matched_agreement_rate: float | None
    matched_accuracy_by_runner: dict[str, MatchedAccuracy]
    excluded: dict[str, int]
    pairs: tuple[MatchedPair, ...]
    verifications: tuple[MatchVerification, ...]


@dataclass(frozen=True)
class _CandidateProof:
    slot: tuple[str | None, str | None, str | None, str | None, int | None, int | None]
    runner_key: str
    arm: str | None
    core_valid: bool
    case_bundle_hash: str | None
    grading_rules_hash: str | None
    case_error: str | None
    grading_error: str | None

    @property
    def proof_error(self) -> str | None:
        return self.case_error or self.grading_error

    @property
    def verifiable(self) -> bool:
        return self.case_bundle_hash is not None and self.grading_rules_hash is not None


def _clean_token(value: object, *, lower: bool = False) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    token = value.strip()
    return token.lower() if lower else token


def _positive_int(value: object) -> int | None:
    return value if type(value) is int and value >= 1 else None


def _inspect_candidate(candidate: MatchCandidate) -> _CandidateProof:
    repo = _clean_token(candidate.repo, lower=True)
    ticket_id = _clean_token(candidate.ticket_id)
    head = _clean_token(candidate.head, lower=True)
    if candidate.base_commit is None:
        base_commit, base_ok = None, True
    else:
        base_commit = _clean_token(candidate.base_commit, lower=True)
        base_ok = base_commit is not None
    runner = _clean_token(candidate.runner, lower=True)
    arm = _clean_token(candidate.arm, lower=True)
    review_round = _positive_int(candidate.round)
    attempt = _positive_int(candidate.attempt)
    core_valid = (
        base_ok
        and arm in ("primary", "shootout")
        and None not in (repo, ticket_id, head, runner, review_round, attempt)
    )
    slot = (repo, ticket_id, head, base_commit, review_round, attempt)

    bundle_hash: str | None = None
    case_error: str | None = None
    case_ids: set[str] = set()
    invalid_ids_type = candidate.scenario_ids is not None and (
        isinstance(candidate.scenario_ids, (str, bytes))
        or not isinstance(candidate.scenario_ids, Sequence)
    )
    invalid_cases_type = candidate.cases is not None and (
        isinstance(candidate.cases, (str, bytes))
        or not isinstance(candidate.cases, Sequence)
    )
    if candidate.case_proof_error is not None:
        case_error = candidate.case_proof_error
    elif invalid_ids_type or invalid_cases_type:
        case_error = "unverifiable-legacy-case"
    elif candidate.scenario_ids is not None and len(candidate.scenario_ids) == 0:
        case_error = "empty-scenarios"
    elif candidate.cases is not None and len(candidate.cases) == 0:
        case_error = "unverifiable-legacy-case" if candidate.scenario_ids else "empty-scenarios"
    elif candidate.cases is None:
        case_error = "unverifiable-legacy-case" if candidate.scenario_ids else "insufficient-identity"
    else:
        try:
            bundle_hash = scenario_bundle_hash(candidate.cases)
        except ValueError:
            case_error = "unverifiable-legacy-case"
        else:
            case_ids = {case.id for case in candidate.cases}
            if candidate.scenario_ids is not None:
                declared = [_clean_token(item) for item in candidate.scenario_ids]
                if (
                    any(item is None for item in declared)
                    or len(set(declared)) != len(declared)
                    or set(declared) != case_ids
                ):
                    bundle_hash, case_error = None, "unverifiable-legacy-case"

    rules_hash: str | None = None
    grading_error: str | None = None
    if candidate.grading_proof_error is not None:
        grading_error = candidate.grading_proof_error
    elif not isinstance(candidate.grading_rules, GradingRules):
        grading_error = "missing-grading-rules"
    elif bundle_hash is not None and not (
        set(candidate.grading_rules.regression) <= case_ids
        and set(candidate.grading_rules.new) <= case_ids
    ):
        grading_error = "missing-grading-rules"
    else:
        rules_hash = candidate.grading_rules.fingerprint()

    return _CandidateProof(
        slot=slot,
        runner_key=runner or "unknown",
        arm=arm,
        core_valid=core_valid,
        case_bundle_hash=bundle_hash,
        grading_rules_hash=rules_hash,
        case_error=case_error,
        grading_error=grading_error,
    )


def _resolve_truth(candidate: MatchCandidate) -> str | None:
    runner = _clean_token(candidate.runner, lower=True)
    ruled_by = _clean_token(candidate.ruled_by, lower=True)
    if ruled_by is not None and runner is not None and ruled_by == runner:
        return None
    truth = candidate.truth_result
    if truth is not None and truth not in ("PASS", "FAIL"):
        raise ValueError("invalid truth result")
    ruling = candidate.ruling
    if ruling is not None and ruling not in ("right", "wrong"):
        raise ValueError("invalid ruling")
    from_ruling: str | None = None
    if ruling is not None and ruled_by is not None and candidate.result in ("PASS", "FAIL"):
        if ruling == "right":
            from_ruling = candidate.result
        else:
            from_ruling = "FAIL" if candidate.result == "PASS" else "PASS"
    if truth is not None and from_ruling is not None and truth != from_ruling:
        raise ValueError("conflicting truth and ruling")
    return truth or from_ruling


def _pair_proof_error(p_err: str | None, s_err: str | None) -> str | None:
    priority = ("empty-scenarios", "unverifiable-legacy-case", "insufficient-identity", "missing-grading-rules")
    for reason in priority:
        if p_err == reason or s_err == reason:
            return reason
    return p_err or s_err


def _verify_proofs(
    primary: MatchCandidate,
    p_proof: _CandidateProof,
    shootout: MatchCandidate,
    s_proof: _CandidateProof,
) -> MatchVerification:
    shared_bundle = (
        p_proof.case_bundle_hash
        if p_proof.case_bundle_hash is not None and p_proof.case_bundle_hash == s_proof.case_bundle_hash
        else None
    )
    shared_rules = (
        p_proof.grading_rules_hash
        if p_proof.grading_rules_hash is not None and p_proof.grading_rules_hash == s_proof.grading_rules_hash
        else None
    )

    def reject(reason: str) -> MatchVerification:
        return MatchVerification(
            matched=False,
            reason=reason,
            case_bundle_hash=shared_bundle,
            grading_rules_hash=shared_rules,
            primary_verifiable=p_proof.verifiable,
            shootout_verifiable=s_proof.verifiable,
        )

    if not p_proof.core_valid or not s_proof.core_valid or p_proof.arm != "primary" or s_proof.arm != "shootout":
        return reject("insufficient-identity")
    if p_proof.slot != s_proof.slot:
        return reject("mismatched-identity")
    case_err = _pair_proof_error(p_proof.case_error, s_proof.case_error)
    if case_err is not None:
        return reject(case_err)
    grading_err = _pair_proof_error(p_proof.grading_error, s_proof.grading_error)
    if grading_err is not None:
        return reject(grading_err)
    if shared_bundle is None:
        return reject("mismatched-scenario-definition")
    if shared_rules is None:
        return reject("mismatched-grading-rules")
    if p_proof.runner_key == s_proof.runner_key:
        return reject("same-runner")
    if (
        primary.state != "reported"
        or shootout.state != "reported"
        or primary.result not in ("PASS", "FAIL")
        or shootout.result not in ("PASS", "FAIL")
    ):
        return reject("incomplete-result")
    return MatchVerification(
        matched=True,
        reason=None,
        case_bundle_hash=shared_bundle,
        grading_rules_hash=shared_rules,
        primary_verifiable=True,
        shootout_verifiable=True,
    )


def verify_matched_pair(primary: MatchCandidate, shootout: MatchCandidate) -> MatchVerification:
    return _verify_proofs(primary, _inspect_candidate(primary), shootout, _inspect_candidate(shootout))


def _spilled_keys(detail: Mapping[str, object]) -> frozenset[str] | None:
    if SPILLED_MARKER not in detail:
        return frozenset()
    raw = detail[SPILLED_MARKER]
    if not isinstance(raw, list) or not all(isinstance(key, str) for key in raw):
        return None
    return frozenset(raw)


def _resolve_scope_evidence(
    detail: Mapping[str, object],
    run: Mapping[str, object],
    job: Mapping[str, object],
) -> tuple[str | None, bool]:
    observed: set[str] = set()
    for raw_scope in (detail.get("scope"), run.get("scope"), job.get("scope")):
        if raw_scope is None:
            continue
        token = _clean_token(raw_scope)
        if token is None:
            return None, True
        observed.add(token)
    if len(observed) > 1:
        return None, True
    return next(iter(observed), None), False


def _explicit_grading_rules_consistent(
    rules: GradingRules,
    detail: Mapping[str, object],
    observed_scope: str | None,
    scope_invalid: bool,
) -> bool:
    if scope_invalid or (observed_scope is not None and observed_scope != rules.scope):
        return False
    try:
        if "regression" in detail and _string_set_tuple(detail["regression"], "regression") != rules.regression:
            return False
        if "new" in detail and _string_set_tuple(detail["new"], "new") != rules.new:
            return False
        if "require_clean_audit" in detail:
            raw_clean = detail["require_clean_audit"]
            if type(raw_clean) is not bool or raw_clean != rules.require_clean_audit:
                return False
        has_policy, observed_policy = _extract_exploration_policy(detail)
        if has_policy and not _policies_equal(observed_policy, rules.exploration_policy):
            return False
    except ValueError:
        return False
    return True


def candidate_from_rows(
    job: Mapping[str, object],
    run: Mapping[str, object],
    *,
    truth_result: str | None = None,
) -> MatchCandidate:
    raw_detail = job.get("detail")
    if isinstance(raw_detail, Mapping):
        detail: Mapping[str, object] = raw_detail
    elif isinstance(raw_detail, str):
        detail = as_object(raw_detail) or {}
    else:
        detail = {}

    spilled = _spilled_keys(detail)
    spilled_malformed = spilled is None
    spilled_keys = frozenset() if spilled is None else spilled

    scenario_ids: tuple[str, ...] | None = None
    cases: tuple[ImmutableScenarioCase, ...] | None = None
    case_error: str | None = None

    if spilled_malformed or bool(spilled_keys & _CASE_DETAIL_KEYS):
        case_error = "unverifiable-legacy-case"

    if case_error is None and "scenarios" in detail and detail["scenarios"] is not None:
        raw_ids = detail["scenarios"]
        if not isinstance(raw_ids, list):
            case_error = "unverifiable-legacy-case"
        elif not raw_ids:
            scenario_ids = ()
        else:
            cleaned: list[str] = []
            for item in raw_ids:
                token = _clean_token(item)
                if token is None:
                    case_error = "unverifiable-legacy-case"
                    break
                cleaned.append(token)
            if case_error is None:
                if len(set(cleaned)) != len(cleaned):
                    case_error = "unverifiable-legacy-case"
                else:
                    scenario_ids = tuple(cleaned)

    if case_error is None and "live" in detail and detail["live"] is not None:
        raw_live = detail["live"]
        if not isinstance(raw_live, list):
            case_error = "unverifiable-legacy-case"
        elif not raw_live:
            cases = ()
        else:
            try:
                cases = tuple(ImmutableScenarioCase.from_dict(item) for item in raw_live)
            except ValueError:
                case_error = "unverifiable-legacy-case"

    grading_rules: GradingRules | None = None
    grading_error: str | None = None
    observed_scope, scope_invalid = _resolve_scope_evidence(detail, run, job)
    if spilled_malformed or bool(spilled_keys & _GRADING_DETAIL_KEYS):
        grading_error = "missing-grading-rules"
    elif "grading_rules" in detail and detail["grading_rules"] is not None:
        raw_rules = detail["grading_rules"]
        try:
            parsed_rules = (
                raw_rules if isinstance(raw_rules, GradingRules) else GradingRules.from_dict(raw_rules)
            )
        except ValueError:
            grading_error = "missing-grading-rules"
        else:
            if _explicit_grading_rules_consistent(parsed_rules, detail, observed_scope, scope_invalid):
                grading_rules = parsed_rules
            else:
                grading_error = "missing-grading-rules"
    else:
        if (
            scope_invalid
            or observed_scope is None
            or "regression" not in detail
            or "new" not in detail
        ):
            grading_error = "missing-grading-rules"
        else:
            require_clean = detail.get("require_clean_audit", True)
            if type(require_clean) is not bool:
                grading_error = "missing-grading-rules"
            else:
                try:
                    _, policy = _extract_exploration_policy(detail)
                    grading_rules = GradingRules(
                        scope=observed_scope,
                        regression=_string_set_tuple(detail["regression"], "regression"),
                        new=_string_set_tuple(detail["new"], "new"),
                        require_clean_audit=require_clean,
                        exploration_policy=policy,
                    )
                except ValueError:
                    grading_error = "missing-grading-rules"

    ticket_raw = run.get("ticket_id") if run.get("ticket_id") is not None else job.get("ticket_id")
    ticket_id = str(ticket_raw).strip() if isinstance(ticket_raw, (str, int)) and not isinstance(ticket_raw, bool) else None
    if "base_commit" in spilled_keys:
        base_commit: str | None = ""
    else:
        raw_base = detail.get("base_commit")
        base_commit = raw_base if isinstance(raw_base, str) else ("" if raw_base is not None else None)
    return MatchCandidate(
        repo=_clean_token(run.get("repo") or job.get("repo"), lower=True),
        ticket_id=ticket_id or None,
        head=_clean_token(run.get("head") or job.get("head") or detail.get("head"), lower=True),
        base_commit=base_commit,
        runner=_clean_token(run.get("runner") or detail.get("runner"), lower=True),
        arm=_clean_token(run.get("arm") or detail.get("arm"), lower=True),
        round=_positive_int(run.get("round")),
        attempt=_positive_int(run.get("attempt") if "attempt" in run else job.get("attempt")),
        result=_clean_token(run.get("result")),
        state=_clean_token(run.get("state"), lower=True) or "unreported",
        scenario_ids=scenario_ids,
        cases=cases,
        grading_rules=grading_rules,
        case_proof_error=case_error,
        grading_proof_error=grading_error,
        truth_result=truth_result,
        ruling=_clean_token(run.get("ruling"), lower=True),
        ruled_by=_clean_token(run.get("ruled_by"), lower=True),
    )


def compare_matched_pairs(runs: Sequence[MatchCandidate]) -> MatchedComparison:
    coverage_by_runner: Counter[str] = Counter()
    unverifiable_by_runner: Counter[str] = Counter()
    excluded: Counter[str] = Counter({reason: 0 for reason in MATCHED_PAIR_EXCLUSIONS})

    groups: dict[
        tuple[str, str, str, str | None, int, int],
        dict[str, list[tuple[MatchCandidate, _CandidateProof]]],
    ] = defaultdict(lambda: defaultdict(list))
    arms_on_head: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    unidentified: list[tuple[MatchCandidate, _CandidateProof]] = []
    verifiable_runs = 0

    for candidate in runs:
        proof = _inspect_candidate(candidate)
        coverage_by_runner[proof.runner_key] += 1
        if proof.verifiable:
            verifiable_runs += 1
        else:
            unverifiable_by_runner[proof.runner_key] += 1
        repo, ticket_id, head, base_commit, review_round, attempt = proof.slot
        if (
            not proof.core_valid
            or proof.arm is None
            or repo is None
            or ticket_id is None
            or head is None
            or review_round is None
            or attempt is None
        ):
            unidentified.append((candidate, proof))
            continue
        valid_slot = (repo, ticket_id, head, base_commit, review_round, attempt)
        groups[valid_slot][proof.arm].append((candidate, proof))
        arms_on_head[(repo, ticket_id, head)].add(proof.arm)

    ambiguous: set[tuple[str, str, str, str | None, int, int]] = set()
    for _, proof in unidentified:
        duplicates = {
            slot
            for slot, arms in groups.items()
            if proof.arm in arms and all(a is None or a == b for a, b in zip(proof.slot, slot))
        }
        ambiguous |= duplicates
        if duplicates:
            excluded["ambiguous-arms"] += 1
        else:
            excluded["insufficient-identity"] += 1

    pairs: list[MatchedPair] = []
    verifications: list[MatchVerification] = []
    accuracy_counts: dict[str, list[int]] = {}
    agreed_pairs = 0
    disagreed_pairs = 0

    for slot, arms in groups.items():
        repo, ticket_id, head, base_commit, review_round, attempt = slot
        primaries = arms.get("primary", [])
        shootouts = arms.get("shootout", [])
        members = len(primaries) + len(shootouts)
        if slot in ambiguous or len(primaries) > 1 or len(shootouts) > 1:
            excluded["ambiguous-arms"] += members
            continue
        if not primaries or not shootouts:
            alone, alone_proof = (primaries or shootouts)[0]
            other_arm = "shootout" if primaries else "primary"
            if alone_proof.proof_error is not None:
                excluded[alone_proof.proof_error] += 1
            elif alone.state != "reported":
                excluded["incomplete-result"] += 1
            elif other_arm in arms_on_head[(repo, ticket_id, head)]:
                excluded["mismatched-identity"] += 1
            else:
                excluded["missing-counterpart"] += 1
            continue

        primary, p_proof = primaries[0]
        shootout, s_proof = shootouts[0]
        verification = _verify_proofs(primary, p_proof, shootout, s_proof)
        verifications.append(verification)
        if not verification.matched:
            excluded[verification.reason or "insufficient-identity"] += 2
            continue

        p_truth = _resolve_truth(primary)
        s_truth = _resolve_truth(shootout)
        pair_truth = None if (p_truth is not None and s_truth is not None and p_truth != s_truth) else (p_truth or s_truth)
        agreed = primary.result == shootout.result
        if agreed:
            agreed_pairs += 1
        else:
            disagreed_pairs += 1
        if pair_truth is not None:
            for runner_name, result in ((p_proof.runner_key, primary.result), (s_proof.runner_key, shootout.result)):
                tally = accuracy_counts.setdefault(runner_name, [0, 0])
                tally[1] += 1
                if result == pair_truth:
                    tally[0] += 1

        pairs.append(
            MatchedPair(
                repo=repo,
                ticket_id=ticket_id,
                head=head,
                base_commit=base_commit,
                round=review_round,
                attempt=attempt,
                case_bundle_hash=str(verification.case_bundle_hash),
                grading_rules_hash=str(verification.grading_rules_hash),
                primary_runner=p_proof.runner_key,
                primary_result=str(primary.result),
                shootout_runner=s_proof.runner_key,
                shootout_result=str(shootout.result),
                agreed=agreed,
                truth_result=pair_truth,
            )
        )

    pairs.sort(key=lambda p: (p.repo, p.ticket_id, p.head, p.round, p.attempt, p.case_bundle_hash))
    comparable_pairs = len(pairs)
    accuracy_by_runner = {
        runner: MatchedAccuracy(correct=correct, scored=scored, accuracy=(correct / scored if scored else None))
        for runner, (correct, scored) in sorted(accuracy_counts.items())
    }
    return MatchedComparison(
        coverage_runs=len(runs),
        coverage_by_runner=dict(sorted(coverage_by_runner.items())),
        verifiable_runs=verifiable_runs,
        unverifiable_runs=len(runs) - verifiable_runs,
        unverifiable_by_runner=dict(sorted(unverifiable_by_runner.items())),
        comparable_pairs=comparable_pairs,
        agreed_pairs=agreed_pairs,
        disagreed_pairs=disagreed_pairs,
        matched_agreement_rate=(agreed_pairs / comparable_pairs if comparable_pairs else None),
        matched_accuracy_by_runner=accuracy_by_runner,
        excluded={reason: excluded[reason] for reason in MATCHED_PAIR_EXCLUSIONS},
        pairs=tuple(pairs),
        verifications=tuple(verifications),
    )
