from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path
from statistics import NormalDist
from types import MappingProxyType
from typing import Literal, get_args

from lib import eval_lane_health, qa_lane_diagnosis
from lib.eval_qa_attribution import ClassifiedRun
from lib.eval_report import QA_PAIR_EXCLUSIONS, QA_RESULTS, QA_SCOPES
from lib.factory_md import QA_RUNNERS
from lib.job_detail import MARKER as SPILLED_MARKER, as_object
from lib.qa_attribution import Attribution, Cause, Role
from lib.qa_audit import Gap, GapKind, RunIdentity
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


def _jobless_no_scenarios(runs: Sequence[dict], cutoff: float) -> int:
    count = 0
    seen: set[str] = set()
    for row in runs:
        if row.get("job_id") is not None or row.get("scope") != "none" or row.get("reason") != "qa-no-scenarios":
            continue
        start = row.get("started_at")
        if type(start) not in (int, float) or not math.isfinite(start):
            raise ValueError("invalid run start")
        if start > cutoff:
            continue
        run_id = row.get("run_id")
        if run_id is not None:
            if run_id in seen:
                raise ValueError("duplicate QA run")
            seen.add(run_id)
        count += 1
    return count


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

        jobs = rows("id, state, finished_at, detail, attempt", "jobs", "id")
        by_id = {job["id"]: job for job in jobs}
        runs = rows("job_id, run_id, repo, ticket_id, head, round, attempt, scope, runner, arm, "
                    "state, result, reason, started_at, finished_at",
                    "qa_runs", "job_id")
        lanes = rows("job_id, lane_id, kind, slice, runner, attempt, state, reason, "
                     "started_at, finished_at, launch_called_at, agent_id",
                     "qa_lanes", "job_id")
        usage = []
        fields = ("job_id", "cost_usd", "tokens_unknown", "cost_estimated", "finished_at", "updated_at")
        if set(fields) <= {row["name"] for row in db.execute("PRAGMA table_info(job_telemetry)")}:
            usage = rows(", ".join(fields), "job_telemetry", "job_id")
        no_scenarios = _jobless_no_scenarios(
            [dict(row) for row in db.execute(
                "SELECT run_id, job_id, scope, reason, started_at FROM qa_runs "
                "WHERE job_id IS NULL AND scope = 'none' AND reason = 'qa-no-scenarios'"
            )],
            cutoff,
        )
        return [row | by_id[row["id"]] for row in selected], runs, lanes, usage, no_scenarios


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


@dataclass(frozen=True)
class _Assignment:
    frozen: FrozenJob
    job: dict
    detail: dict
    run: dict
    lanes: list[dict]
    usage: dict


def _freeze(
    jobs: list[dict], runs: list[dict], lanes: list[dict], usage: list[dict], until: datetime, limit: int,
) -> tuple[FrozenExport, list[_Assignment]]:
    cutoff = until.timestamp()
    by_job = _index_runs(runs, cutoff)
    telemetry = {row["job_id"]: row for row in usage}
    assignments = []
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
        job_lanes = []
        for lane in sorted(attempts[job["id"]], key=lambda l: (l["started_at"], l["lane_id"])):
            obs = _observation(lane, repo, cluster, head, cutoff)
            observations[repo].append(obs)
            job_lanes.append(obs)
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
        assignments.append(_Assignment(frozen[-1], job, detail, run, job_lanes, telemetry.get(job["id"], {})))

    groups = _census(observations, projects, until)
    totals = {"head": 0, "base": 0}
    for group in groups:
        totals["head" if group["kind"] == "head" else "base"] += group["attempts"]
    assigned_counts = Counter(j.assigned for j in frozen)
    served_counts = Counter(j.served for j in frozen)
    snapshot = FrozenExport(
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
    return snapshot, assignments


def _load(
    until: datetime, limit: int, db: Path | None, fixture: Path | None,
) -> tuple[FrozenExport, list[_Assignment], int]:
    if until.utcoffset() != timedelta(0) or type(limit) is not int or limit < 1:
        raise ValueError("expected a UTC cutoff and a positive limit")
    cutoff = until.timestamp()
    if db is not None and fixture is None:
        jobs, runs, lanes, usage, no_scenarios = _snapshot(db, cutoff, limit)
    elif fixture is not None and db is None:
        data = json.loads(fixture.read_text(encoding="utf-8"))
        all_runs = data.get("qa_runs", [])
        shootouts = {r.get("job_id") for r in all_runs if r.get("arm") == "shootout"}
        jobs = _latest(data["jobs"], cutoff, limit, shootouts)
        ids = {job["id"] for job in jobs}
        if len(ids) != len(jobs):
            raise ValueError("duplicate QA job")
        runs = [r for r in all_runs if r.get("job_id") in ids]
        lanes = [l for l in data.get("qa_lanes", []) if l["job_id"] in ids]
        usage = [u for u in data.get("job_telemetry", []) if u["job_id"] in ids]
        no_scenarios = _jobless_no_scenarios(all_runs, cutoff)
    else:
        raise ValueError("expected exactly one snapshot")
    snapshot, assignments = _freeze(jobs, runs, lanes, usage, until, limit)
    return snapshot, assignments, no_scenarios


def export(*, until: datetime, limit: int, db: Path | None = None, fixture: Path | None = None) -> FrozenExport:
    snapshot, _, _ = _load(until, limit, db, fixture)
    return snapshot


def format_criteria_digest(digest: str) -> str:
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid criteria digest")
    return bytes.fromhex(digest).hex(":", 8)


def _render_fields(items: list[tuple[str, object]]) -> dict:
    record = dict(items)
    if "criteria_digest" in record:
        record["criteria_digest"] = format_criteria_digest(record["criteria_digest"])
    return record


def render(report: FrozenExport | ProviderReport | SampleBudget | EvaluationReport) -> str:
    output = json.dumps(asdict(report, dict_factory=_render_fields), sort_keys=True, allow_nan=False)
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
    evidence_valid: bool | None = None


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
class MatchedAssignment:
    repo: str
    ticket_id: str
    head: str
    base_commit: str | None
    round: int
    attempt: int
    primary_runner: str
    primary_returned: bool
    primary_evidence_valid: bool | None
    shootout_runner: str
    shootout_returned: bool
    shootout_evidence_valid: bool | None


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
    assignments: tuple[MatchedAssignment, ...] = ()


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


def _resolve_truth(candidate: MatchCandidate, participants: set[str]) -> str | None:
    ruled_by = _clean_token(candidate.ruled_by, lower=True)
    if ruled_by is not None and ruled_by in participants:
        ruled_by = None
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
    evidence_valid: bool | None = None,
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
        evidence_valid=evidence_valid,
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
    assignments: list[MatchedAssignment] = []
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
        if verification.matched or (
            verification.reason == "incomplete-result"
            and primary.state in ("reported", "unreported")
            and shootout.state in ("reported", "unreported")
        ):
            p_returned = primary.state == "reported" and primary.result in ("PASS", "FAIL")
            s_returned = shootout.state == "reported" and shootout.result in ("PASS", "FAIL")
            assignments.append(
                MatchedAssignment(
                    repo=repo,
                    ticket_id=ticket_id,
                    head=head,
                    base_commit=base_commit,
                    round=review_round,
                    attempt=attempt,
                    primary_runner=p_proof.runner_key,
                    primary_returned=p_returned,
                    primary_evidence_valid=primary.evidence_valid if p_returned else None,
                    shootout_runner=s_proof.runner_key,
                    shootout_returned=s_returned,
                    shootout_evidence_valid=shootout.evidence_valid if s_returned else None,
                )
            )
        if not verification.matched:
            excluded[verification.reason or "insufficient-identity"] += 2
            continue

        participants = {p_proof.runner_key, s_proof.runner_key}
        p_truth = _resolve_truth(primary, participants)
        s_truth = _resolve_truth(shootout, participants)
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
    assignments.sort(key=lambda a: (a.repo, a.ticket_id, a.head, a.round, a.attempt))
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
        assignments=tuple(assignments),
    )


@dataclass(frozen=True)
class ScenarioTruth:
    identity: RunIdentity
    scenario_id: str
    case_hash: str | None
    result: str | None
    judged_by: str
    judged_at: float
    in_assigned_scope: bool | None


def _load_json(path: Path) -> object:
    def unique_fields(pairs):
        record = dict(pairs)
        if len(record) != len(pairs):
            raise ValueError("duplicate JSON field")
        return record

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)


def _record(raw: object, model: type, *, optional: tuple[str, ...] = ()) -> Mapping:
    if not isinstance(raw, Mapping) or set(raw).union(optional) != {field.name for field in fields(model)}:
        raise ValueError(f"invalid {model.__name__} fields")
    return raw


def _input_text(value: object, field: str) -> str:
    text = _nonempty_str(value, field)
    if field in ("head", "base_commit", "current_head", "case_hash", "run_id") and re.fullmatch("[0-9a-fA-F]+", text):
        return text
    if redact(text) != text:
        raise ValueError(f"unsafe {field}")
    return text


def _identity_from_mapping(raw: object) -> RunIdentity:
    identity = _record(raw, RunIdentity)
    return RunIdentity(
        repo=_input_text(identity["repo"], "repo").lower(),
        run_id=_input_text(identity["run_id"], "run_id"),
        head=_input_text(identity["head"], "head").lower(),
        base_commit=_input_text(identity["base_commit"], "base_commit").lower(),
        current_head=_input_text(identity["current_head"], "current_head").lower(),
    )


def _scenario_prediction(raw: object) -> Attribution | Literal["verified"] | None:
    if raw is None:
        return None
    if raw == "verified":
        return "verified"
    row = _record(raw, Attribution)
    if row["cause"] not in get_args(Cause) or row["role"] not in get_args(Role):
        raise ValueError("invalid attribution")
    return Attribution(row["cause"], row["role"], _input_text(row["observation"], "observation"))


def _gap_from_mapping(raw: object) -> Gap:
    row = _record(raw, Gap)
    lane = row["lane"]
    if row["kind"] not in get_args(GapKind) or (lane is not None and type(lane) is not int):
        raise ValueError("invalid audit gap")
    scenario = None if row["scenario"] is None else _input_text(row["scenario"], "scenario")
    return Gap(row["kind"], scenario, lane, _input_text(row["detail"], "detail"))


def evidence_from_rows(raw: object) -> tuple[ClassifiedRun, ...]:
    if not isinstance(raw, list):
        raise ValueError("expected an array of classified runs")
    runs = []
    for item in raw:
        row = _record(item, ClassifiedRun)
        if row["result"] not in (*QA_RESULTS, None) or not isinstance(row["scenarios"], Mapping):
            raise ValueError("invalid classified run")
        scenarios = {}
        for key, value in row["scenarios"].items():
            sid = _input_text(key, "scenario_id")
            if sid in scenarios:
                raise ValueError("duplicate scenario")
            scenarios[sid] = _scenario_prediction(value)
        audit = row["audit"]
        if isinstance(audit, list):
            audit = tuple(_gap_from_mapping(gap) for gap in audit)
        elif audit != "clean":
            raise ValueError("invalid audit")
        runs.append(ClassifiedRun(_identity_from_mapping(row["identity"]), _input_text(row["runner"], "runner"),
                                  row["result"], scenarios, audit))
    return tuple(runs)


def load_evidence(path: Path) -> tuple[ClassifiedRun, ...]:
    return evidence_from_rows(_load_json(path))


def truth_from_rows(raw: object) -> tuple[ScenarioTruth, ...]:
    if not isinstance(raw, list):
        raise ValueError("expected an array of scenario rulings")
    rulings = []
    for item in raw:
        row = _record(item, ScenarioTruth, optional=("case_hash",))
        case_hash = row.get("case_hash")
        judged_at = row["judged_at"]
        scope = row["in_assigned_scope"]
        if type(judged_at) not in (int, float) or not math.isfinite(judged_at):
            raise ValueError("invalid ruling time")
        if row["result"] not in ("PASS", "FAIL", None) or (scope is not None and type(scope) is not bool):
            raise ValueError("invalid scenario ruling")
        rulings.append(ScenarioTruth(
            _identity_from_mapping(row["identity"]), _input_text(row["scenario_id"], "scenario_id"),
            None if case_hash is None else _input_text(case_hash, "case_hash"),
            row["result"], _input_text(row["judged_by"], "judged_by"), judged_at, scope,
        ))
    return tuple(rulings)


def load_truth(path: Path) -> tuple[ScenarioTruth, ...]:
    return truth_from_rows(_load_json(path))


@dataclass(frozen=True)
class ClusterInterval:
    successes: int
    total: int
    rate: float | None
    n_clusters: int
    effective_clusters: float
    standard_error: float | None
    low: float | None
    high: float | None


@dataclass(frozen=True)
class AssignmentYield:
    eligible: int
    first_returns: int
    usable_evidence: int
    independently_graded: int
    verified_correct: int
    ungraded_possible: int
    confirmed: ClusterInterval
    possible: ClusterInterval


@dataclass(frozen=True)
class ProviderMetrics:
    first_return: ClusterInterval
    evidence_valid: ClusterInterval
    accuracy: ClusterInterval
    accuracy_confirmed: ClusterInterval
    accuracy_possible: ClusterInterval
    verified_yield: AssignmentYield
    outcomes: dict[str, int]
    no_result_minutes: float
    missing_handover_minutes: float
    assignment_retries: int
    lane_retries: int
    timed_verdicts: int
    p50_seconds: float | None
    p90_seconds: float | None
    accepted_lane_verdicts: int
    accepted_lane_p50_seconds: float | None
    accepted_lane_p90_seconds: float | None
    measured_jobs: int
    measured_cost_usd: float | None
    measured_correct_jobs: int
    cost_per_correct_usd: float | None
    fallbacks: int
    unallocated: int


@dataclass(frozen=True)
class Effect:
    metric: str
    left: str
    right: str
    delta: float
    low: float
    high: float
    clears_minimum: bool


@dataclass(frozen=True)
class Stratum:
    journey: int | None
    scope: str
    environment_version: int | None
    providers: dict[str, ProviderMetrics]


@dataclass(frozen=True)
class ProviderReport:
    until: str
    limit: int
    providers: dict[str, ProviderMetrics]
    strata: tuple[Stratum, ...]
    excluded: dict[str, int]
    min_useful_effect: float
    effects: tuple[Effect, ...]
    first_created_at: float | None
    accepted_lane_excluded: dict[str, int]


@dataclass(frozen=True)
class AnalysisCriteria:
    frozen_at: str
    baseline: str
    exploration: str
    min_reliability: float
    min_accuracy: float
    noninferiority_margin: float
    min_useful_effect: float
    alpha: float
    power: float
    icc: float
    mean_cluster_size: float
    baseline_reliability: float
    baseline_accuracy: float

    def __post_init__(self) -> None:
        frozen = qa_lane_diagnosis.parse_utc(_nonempty_str(self.frozen_at, "frozen_at"))
        object.__setattr__(self, "frozen_at", frozen.isoformat().replace("+00:00", "Z"))
        if self.baseline not in QA_RUNNERS or self.exploration not in QA_RUNNERS or self.baseline == self.exploration:
            raise ValueError("expected two distinct QA runners")
        for field in fields(self):
            name = field.name
            if name in ("frozen_at", "baseline", "exploration"):
                continue
            value = getattr(self, name)
            if type(value) not in (int, float) or not 0 <= value <= sys.float_info.max:
                raise ValueError(f"{name} must be a finite nonnegative number")
            if name == "mean_cluster_size":
                if value < 1:
                    raise ValueError("mean_cluster_size must be at least one")
            elif name == "icc":
                if value > 1:
                    raise ValueError("icc must be in [0, 1]")
            elif not 0 < value < 1:
                raise ValueError(f"{name} must be in (0, 1)")
            object.__setattr__(self, name, float(value) or 0.0)
        for rate in (self.baseline_reliability, self.baseline_accuracy):
            if self.min_useful_effect > max(rate, 1 - rate):
                raise ValueError("minimum useful effect is unreachable from the baseline")


def criteria_from_mapping(raw: object) -> AnalysisCriteria:
    return AnalysisCriteria(**_record(raw, AnalysisCriteria))


def load_criteria(path: Path) -> AnalysisCriteria:
    return criteria_from_mapping(_load_json(path))


def criteria_digest(criteria: AnalysisCriteria) -> str:
    return _canonical_digest(asdict(criteria))


@dataclass(frozen=True)
class MetricBudget:
    assignments_per_arm: int
    prs_per_arm: int


@dataclass(frozen=True)
class SampleBudget:
    criteria_digest: str
    design_effect: float
    first_return: MetricBudget
    accuracy: MetricBudget
    assignments_per_arm: int
    prs_per_arm: int


def prospective_sample_budget(criteria: AnalysisCriteria) -> SampleBudget:
    normal = NormalDist()
    z_alpha = -normal.inv_cdf(criteria.alpha / 2)
    z_power = normal.inv_cdf(criteria.power)
    m = criteria.mean_cluster_size
    design_effect = 1 + (m - 1) * criteria.icc
    delta = criteria.min_useful_effect

    def per_arm(baseline: float) -> MetricBudget:
        alternative = baseline - delta if baseline >= 0.5 else baseline + delta
        pooled = (baseline + alternative) / 2
        null_sd = math.sqrt(2 * pooled * (1 - pooled))
        alternative_sd = math.sqrt(baseline * (1 - baseline) + alternative * (1 - alternative))
        try:
            n = (max(0, z_alpha * null_sd + z_power * alternative_sd) / delta) ** 2
            assignments = max(1, math.ceil(n * design_effect))
        except OverflowError as exc:
            raise ValueError("sample budget exceeds numeric range") from exc
        return MetricBudget(assignments, math.ceil(assignments / m))

    first_return = per_arm(criteria.baseline_reliability)
    accuracy = per_arm(criteria.baseline_accuracy)
    return SampleBudget(
        criteria_digest(criteria), design_effect, first_return, accuracy,
        max(first_return.assignments_per_arm, accuracy.assignments_per_arm),
        max(first_return.prs_per_arm, accuracy.prs_per_arm),
    )


@dataclass(frozen=True)
class ComparisonVerdict:
    design: str
    left: str
    right: str
    verdict: str
    favors: str | None
    reasons: tuple[str, ...]
    effects: tuple[Effect, ...]


def _interval(observations: list[tuple[tuple[int, int], bool]]) -> ClusterInterval:
    if not observations:
        return ClusterInterval(0, 0, None, 0, 0, None, None, None)
    sizes = Counter(key for key, _ in observations)
    wins = Counter(key for key, success in observations if success)
    n, k = len(observations), len(sizes)
    rate = wins.total() / n
    effective = n**2 / sum(size**2 for size in sizes.values())
    z = 1.96
    center = (effective * rate + z**2 / 2) / (effective + z**2)
    radius = z * math.sqrt(effective * rate * (1 - rate) + z**2 / 4) / (effective + z**2)
    low, high = center - radius, center + radius
    se = None
    if k > 1:
        residuals = (wins[key] - rate * size for key, size in sizes.items())
        se = math.sqrt(k / (k - 1) * math.fsum(r**2 for r in residuals)) / n
        low, high = min(low, rate - z * se), max(high, rate + z * se)
    return ClusterInterval(wins.total(), n, rate, k, effective, se, max(0, low), min(1, high))


def _effect(metric: str, left: str, right: str, a: ClusterInterval, b: ClusterInterval, minimum: float) -> Effect:
    low, high = a.low - b.high, a.high - b.low
    return Effect(metric, left, right, a.rate - b.rate, low, high, low >= minimum or high <= -minimum)


def _effects(providers: dict[str, ProviderMetrics], minimum: float) -> tuple[Effect, ...]:
    results = []
    for left, right in combinations(sorted(providers), 2):
        for metric in ("accuracy", "first_return", "evidence_valid", "verified_yield"):
            a, b = getattr(providers[left], metric), getattr(providers[right], metric)
            if metric == "verified_yield":
                a, b = a.confirmed, b.confirmed
            if a.rate is not None and b.rate is not None:
                results.append(_effect(metric, left, right, a, b, minimum))
    return tuple(results)


@dataclass(frozen=True)
class ExplorationDecision:
    decision: str
    reasons: tuple[str, ...]
    criteria_digest: str
    budget: SampleBudget
    observed: dict[str, dict[str, int]]


@dataclass(frozen=True)
class EvaluationReport:
    criteria: AnalysisCriteria
    criteria_digest: str
    budget: SampleBudget
    report: ProviderReport
    exploration: ExplorationDecision
    comparison: ComparisonVerdict


def evaluate_exploration_retention(
    report: ProviderReport, criteria: AnalysisCriteria, *, frozen_digest: str,
) -> ExplorationDecision:
    budget = prospective_sample_budget(criteria)
    baseline, exploration = criteria.baseline, criteria.exploration
    floors = {"first_return": criteria.min_reliability, "accuracy": criteria.min_accuracy}
    observed = {}
    for runner in (baseline, exploration):
        provider = report.providers.get(runner)
        observed[runner] = {name: getattr(provider, name).n_clusters if provider else 0 for name in floors}

    def result(decision: str, *reasons: str) -> ExplorationDecision:
        return ExplorationDecision(decision, reasons, budget.criteria_digest, budget, observed)

    if frozen_digest != budget.criteria_digest or report.min_useful_effect != criteria.min_useful_effect:
        return result("inconclusive", "criteria-mismatch")
    frozen_at = qa_lane_diagnosis.parse_utc(criteria.frozen_at).timestamp()
    if report.first_created_at is not None and frozen_at >= report.first_created_at:
        return result("inconclusive", "criteria-after-collection")
    fewest = min(count for arm in observed.values() for count in arm.values())
    if not fewest or report.first_created_at is None:
        return result("inconclusive", "no-traffic")
    if fewest < budget.prs_per_arm:
        return result("inconclusive", "under-budget")

    trial_yield = report.providers[exploration].verified_yield
    control_yield = report.providers[baseline].verified_yield

    def decide(floor_interval: ClusterInterval | None = None,
               pair: tuple[ClusterInterval, ClusterInterval] | None = None) -> tuple[str, tuple[str, ...]]:
        bounds = []
        for name, floor in floors.items():
            trial = getattr(report.providers[exploration], name)
            control = getattr(report.providers[baseline], name)
            if name == "accuracy" and pair is not None:
                trial = floor_interval
                effect = _effect(name, exploration, baseline, *pair, criteria.min_useful_effect)
            else:
                effect = _effect(name, exploration, baseline, trial, control, criteria.min_useful_effect)
            bounds.append((trial.low, trial.high, floor, f"{name}-below-floor"))
            bounds.append((effect.low, effect.high, -criteria.noninferiority_margin, f"{name}-inferior"))
        if failed := [reason for _, high, threshold, reason in bounds if high < threshold]:
            return "hold-exploration", tuple(failed)
        if all(low >= threshold for low, _, threshold, _ in bounds):
            return "retain-exploration", ()
        return "inconclusive", ("imprecise",)

    decision, reasons = decide()
    trial, control = report.providers[exploration], report.providers[baseline]
    completions = []
    if trial_yield.ungraded_possible or control_yield.ungraded_possible:
        low, high = ((trial_yield.confirmed, trial_yield.possible) if trial_yield.ungraded_possible
                     else (trial.accuracy, trial.accuracy))
        completions += [decide(low, (trial_yield.confirmed, control_yield.possible)),
                        decide(high, (trial_yield.possible, control_yield.confirmed))]
    completions += [decide(trial.accuracy_confirmed, (trial.accuracy_confirmed, control.accuracy_possible)),
                    decide(trial.accuracy_possible, (trial.accuracy_possible, control.accuracy_confirmed))]
    if any(completion != decision for completion, _ in completions):
        return result("inconclusive", "missing-grades")
    return result(decision, *reasons)


def _minimum(value: object) -> float:
    if type(value) not in (int, float) or not 0 < value <= 1:
        raise ValueError("minimum useful effect must be a proportion in (0, 1]")
    return value


def _verdict(
    design: str, left: str, right: str, effects: list[Effect], minimum: float, blockers: set[str],
    *, missing: set[str] = (), zero_valid: set[str] = (),
    yields: Sequence[tuple[AssignmentYield, AssignmentYield]] = (),
) -> ComparisonVerdict:
    if left == right:
        raise ValueError("compare two different providers")
    accuracy_effects = [e for e in effects if e.metric == "accuracy"]
    reasons = sorted(blockers) or ([] if accuracy_effects else ["no-overlap"])
    verdict, favors = "inconclusive", None
    if not reasons:
        candidate = None
        if all(e.low >= minimum for e in accuracy_effects):
            candidate = left
        elif all(e.high <= -minimum for e in accuracy_effects):
            candidate = right
        elif all(-minimum < e.low and e.high < minimum for e in accuracy_effects):
            unmet = []
            for metric in ("first_return", "evidence_valid"):
                metric_effects = [e for e in effects if e.metric == metric]
                if metric in missing or not metric_effects:
                    unmet.append(f"{metric}-unmeasured")
                elif not all(-minimum < e.low and e.high < minimum for e in metric_effects):
                    if any(e.low >= minimum or e.high <= -minimum for e in metric_effects):
                        unmet.append(f"{metric}-different")
                    else:
                        unmet.append(f"{metric}-imprecise")
            if not unmet and yields:
                if any(a.ungraded_possible or b.ungraded_possible for a, b in yields):
                    if not all(-minimum < a.confirmed.low - b.possible.high
                               and a.possible.high - b.confirmed.low < minimum for a, b in yields):
                        unmet.append("missing-grades")
                else:
                    yield_effects = [_effect("verified_yield", left, right, a.confirmed, b.confirmed, minimum)
                                     for a, b in yields]
                    if any(e.clears_minimum for e in yield_effects):
                        unmet.append("verified_yield-different")
                    elif not all(-minimum < e.low and e.high < minimum for e in yield_effects):
                        unmet.append("verified_yield-imprecise")
            if unmet:
                reasons = unmet
            else:
                verdict = "equivalent"
        else:
            reasons = ["imprecise"]
        if candidate is not None:
            unmet = []
            for metric in ("first_return", "evidence_valid"):
                metric_effects = [e for e in effects if e.metric == metric]
                if metric in missing or not metric_effects:
                    unmet.append(f"{metric}-unmeasured")
                else:
                    oriented = [
                        (e.delta, e.low) if candidate == left else (-e.delta, -e.high)
                        for e in metric_effects
                    ]
                    if any(delta < 0 for delta, _ in oriented):
                        unmet.append(f"{metric}-behind")
                    elif metric == "evidence_valid" and candidate in zero_valid:
                        unmet.append("evidence_valid-invalid")
                    elif any(low < -minimum for _, low in oriented):
                        unmet.append(f"{metric}-imprecise")
            if reason := _yield_shortfall(yields if candidate == left else [(b, a) for a, b in yields], minimum):
                unmet.append(reason)
            if unmet:
                reasons = unmet
            else:
                verdict, favors = "difference", candidate
    return ComparisonVerdict(design, left, right, verdict, favors, tuple(reasons), tuple(effects))


def _yield_shortfall(yields: Sequence[tuple[AssignmentYield, AssignmentYield]], minimum: float) -> str | None:
    worst = [_effect("verified_yield", "", "", a.confirmed, b.possible, minimum) for a, b in yields]
    best = [_effect("verified_yield", "", "", a.possible, b.confirmed, minimum) for a, b in yields]
    if any(e.delta < 0 for e in best):
        return "verified_yield-behind"
    if any(e.delta < 0 for e in worst):
        return "missing-grades"
    if any(e.low < -minimum for e in worst):
        return "missing-grades" if all(e.low >= -minimum for e in best) else "verified_yield-imprecise"
    return None


def compare_paired(comparison: MatchedComparison, left: str, right: str, min_useful_effect: float) -> ComparisonVerdict:
    minimum = _minimum(min_useful_effect)
    if left == right:
        raise ValueError("compare two different providers")
    pair_keys = {left, right}
    scored: dict[str, list] = {left: [], right: []}
    for pair in comparison.pairs:
        results = {pair.primary_runner: pair.primary_result, pair.shootout_runner: pair.shootout_result}
        if pair.attempt != 1 or pair.truth_result is None or results.keys() != pair_keys:
            continue
        for runner, result in results.items():
            scored[runner].append(((pair.repo, pair.ticket_id), result == pair.truth_result))
    returns: dict[str, list] = {left: [], right: []}
    valid: dict[str, list] = {left: [], right: []}
    missing: set[str] = set()
    for item in comparison.assignments:
        runners = {
            item.primary_runner: (item.primary_returned, item.primary_evidence_valid),
            item.shootout_runner: (item.shootout_returned, item.shootout_evidence_valid),
        }
        if item.attempt != 1 or runners.keys() != pair_keys:
            continue
        cluster = (item.repo, item.ticket_id)
        for runner, (returned, evidence_valid) in runners.items():
            returns[runner].append((cluster, returned))
            if returned:
                if type(evidence_valid) is bool:
                    valid[runner].append((cluster, evidence_valid))
                else:
                    missing.add("evidence_valid")
    effects: list[Effect] = []
    if scored[left]:
        effects.append(_effect("accuracy", left, right, _interval(scored[left]), _interval(scored[right]), minimum))
    if returns[left] and returns[right]:
        effects.append(_effect("first_return", left, right, _interval(returns[left]), _interval(returns[right]), minimum))
    else:
        missing.add("first_return")
    zero_valid: set[str] = set()
    if "evidence_valid" not in missing and valid[left] and valid[right]:
        left_valid, right_valid = _interval(valid[left]), _interval(valid[right])
        effects.append(_effect("evidence_valid", left, right, left_valid, right_valid, minimum))
        if not left_valid.successes:
            zero_valid.add(left)
        if not right_valid.successes:
            zero_valid.add(right)
    else:
        missing.add("evidence_valid")
    return _verdict("paired", left, right, effects, minimum, set(), missing=missing, zero_valid=zero_valid)


def compare_unpaired(report: ProviderReport, left: str, right: str) -> ComparisonVerdict:
    if left == right:
        raise ValueError("compare two different providers")
    minimum = _minimum(report.min_useful_effect)
    accuracy_effects: list[Effect] = []
    return_effects: list[Effect] = []
    valid_effects: list[Effect] = []
    yield_effects: list[Effect] = []
    yields: list[tuple[AssignmentYield, AssignmentYield]] = []
    blockers: set[str] = set()
    missing: set[str] = set()
    zero_valid: set[str] = set()
    for stratum in report.strata:
        a, b = stratum.providers.get(left), stratum.providers.get(right)
        if a is None or b is None:
            continue
        has_accuracy = bool(a.accuracy.total and b.accuracy.total)
        has_return = bool(a.first_return.total and b.first_return.total)
        has_valid = bool(a.evidence_valid.total and b.evidence_valid.total)
        if not (has_accuracy or has_return or has_valid):
            continue
        if a.fallbacks or b.fallbacks:
            blockers.add("provider-swap")
        if a.unallocated or b.unallocated:
            blockers.add("unrandomized")
        if has_accuracy:
            accuracy_effects.append(_effect("accuracy", left, right, a.accuracy, b.accuracy, minimum))
            if not has_return:
                missing.add("first_return")
            if not has_valid:
                missing.add("evidence_valid")
        if has_return:
            return_effects.append(_effect("first_return", left, right, a.first_return, b.first_return, minimum))
            yield_effects.append(_effect("verified_yield", left, right, a.verified_yield.confirmed,
                                         b.verified_yield.confirmed, minimum))
            yields.append((a.verified_yield, b.verified_yield))
        if has_valid:
            valid_effects.append(_effect("evidence_valid", left, right, a.evidence_valid, b.evidence_valid, minimum))
            if not a.evidence_valid.successes:
                zero_valid.add(left)
            if not b.evidence_valid.successes:
                zero_valid.add(right)
    effects = [*accuracy_effects, *return_effects, *valid_effects, *yield_effects]
    return _verdict("unpaired", left, right, effects, minimum, blockers, missing=missing, zero_valid=zero_valid,
                    yields=yields)


def _prediction(value: Attribution | str | None) -> str | None:
    if value == "verified":
        return "PASS"
    if isinstance(value, Attribution) and not value.inconclusive:
        return "FAIL"
    return None


def _run_identity(item: _Assignment, candidate: MatchCandidate) -> RunIdentity | None:
    run_id = _clean_token(item.run.get("run_id"))
    if not (run_id and candidate.repo and candidate.head and candidate.base_commit):
        return None
    if candidate.repo != item.job["repo"].lower() or candidate.ticket_id != str(item.job["ticket_id"]):
        return None
    if item.detail.get("run_id", run_id) != run_id:
        return None
    if any(_clean_token(row["head"], lower=True) != candidate.head for row in (item.job, item.detail) if "head" in row):
        return None
    return RunIdentity(candidate.repo, run_id, candidate.head, candidate.base_commit, candidate.head)


def _judgments(
    item: _Assignment, candidate: MatchCandidate, evidence: ClassifiedRun | None, truth: Sequence[ScenarioTruth],
) -> tuple[bool, dict[str, str], frozenset[str], int]:
    job = item.frozen
    cases = {case.id: case.fingerprint() for case in candidate.cases or ()}
    predictions = {}
    if (evidence and evidence.audit == "clean" and not evidence.moved
            and evidence.runner in QA_RUNNERS and evidence.runner == job.head_served and evidence.result == job.result):
        predictions = {sid: _prediction(evidence.scenarios.get(sid)) for sid in cases}
    valid = bool(predictions) and None not in predictions.values()
    if (valid or job.result == "PASS") and ("FAIL" in predictions.values()) != (job.result == "FAIL"):
        valid = False
        predictions.clear()

    outcomes = {}
    rulings = defaultdict(set)
    gaps = set()
    for ruling in truth:
        operator = _clean_token(ruling.judged_by, lower=True)
        if not operator or operator in (job.assigned, job.head_served, job.base_served, candidate.runner):
            continue
        sid = ruling.scenario_id
        if ruling.in_assigned_scope is False or sid not in cases:
            gaps.add((sid, ruling.case_hash))
        elif ruling.in_assigned_scope is True and ruling.case_hash == cases[sid]:
            rulings[sid].add(ruling.result)
    for sid, fingerprint in cases.items():
        expected = next(iter(rulings[sid])) if len(rulings[sid]) == 1 else None
        actual = predictions.get(sid)
        if expected not in ("PASS", "FAIL"):
            outcomes[fingerprint] = "unscored"
        elif actual is None:
            outcomes[fingerprint] = "unproven"
        elif actual == expected:
            outcomes[fingerprint] = "true_pass" if actual == "PASS" else "true_fail"
        else:
            outcomes[fingerprint] = "miss" if actual == "PASS" else "false_alarm"
    supported = frozenset(cases[sid] for sid, actual in predictions.items() if actual is not None)
    return valid, outcomes, supported, len(gaps)


def _measured_cost(row: dict, cutoff: float) -> float | None:
    cost = row.get("cost_usd")
    if (type(cost) in (int, float) and math.isfinite(cost) and cost >= 0
            and row.get("tokens_unknown") == 0 and row.get("cost_estimated") == 0
            and _finished(row, cutoff) and row["finished_at"] <= row.get("updated_at", cutoff) <= cutoff):
        return cost
    return None


def _environment_version(detail: dict) -> str:
    assignment = detail.get("assignment") or {}
    selected = assignment.get("selected") or detail
    version = (selected.get("environment"), selected.get("model"), assignment.get("policy_version"),
               assignment.get("revision"))
    return _canonical_digest(version) if any(version) else "unknown"


@dataclass(frozen=True)
class _Observation:
    cluster: tuple[int, int]
    retry: bool
    returned: bool
    valid: bool
    judgments: dict[str, str]
    supported: frozenset[str]
    coverage_gaps: int
    seconds: float | None
    lane_seconds: float | None
    cost: float | None
    lost: Counter[str]
    lane_retries: int
    lane_retried: bool
    fallback: bool
    allocated: bool


def _metrics(rows: list[_Observation], journey: str | None = None) -> ProviderMetrics:
    first = [row for row in rows if not row.retry]
    returned = [row for row in first if row.returned]
    times = sorted(row.seconds for row in returned if row.seconds is not None)
    lane_times = sorted(row.lane_seconds for row in returned if row.lane_seconds is not None)
    outcomes: Counter[str] = Counter()
    scores, ungraded_scores = [], []
    correct_jobs = 0
    correct = ("true_pass", "true_fail")
    for row in returned:
        if row.lane_retried:
            continue
        if journey is None and row.coverage_gaps:
            outcomes["coverage_gap"] += row.coverage_gaps
        for case, label in row.judgments.items():
            if journey is not None and case != journey:
                continue
            outcomes[label] += 1
            if label != "unscored":
                scores.append((row.cluster, label in correct))
            else:
                ungraded_scores.append((row.cluster, case in row.supported))
        if row.valid and row.cost is not None and all(label in correct for label in row.judgments.values()):
            correct_jobs += 1
    graded = verified = ungraded = 0
    confirmed, possible = [], []
    for row in first:
        labels = set(row.judgments.values()) if row.returned and not row.lane_retried else set()
        graded += bool(labels) and "unscored" not in labels
        is_verified = row.valid and bool(labels) and labels <= set(correct)
        is_possible = row.valid and "unscored" in labels and labels <= {*correct, "unscored"}
        verified += is_verified
        ungraded += is_possible
        confirmed.append((row.cluster, is_verified))
        possible.append((row.cluster, is_verified or is_possible))
    costs = [row.cost for row in rows if row.cost is not None]
    spend = math.fsum(costs) if costs else None
    return ProviderMetrics(
        first_return=_interval([(r.cluster, r.returned) for r in first]),
        evidence_valid=_interval([(r.cluster, r.valid) for r in returned]),
        accuracy=_interval(scores),
        accuracy_confirmed=_interval(scores + [(cluster, False) for cluster, _ in ungraded_scores]),
        accuracy_possible=_interval(scores + ungraded_scores),
        verified_yield=AssignmentYield(
            len(first), len(returned), sum(r.valid for r in returned), graded, verified, ungraded,
            _interval(confirmed), _interval(possible),
        ),
        outcomes=dict(sorted(outcomes.items())),
        no_result_minutes=sum(r.lost["no-result"] for r in rows) / 60,
        missing_handover_minutes=sum(r.lost["missing-handover"] for r in rows) / 60,
        assignment_retries=len(rows) - len(first), lane_retries=sum(r.lane_retries for r in rows),
        timed_verdicts=len(times),
        p50_seconds=qa_lane_diagnosis._percentile(times, 0.5) if times else None,
        p90_seconds=qa_lane_diagnosis._percentile(times, 0.9) if times else None,
        accepted_lane_verdicts=len(lane_times),
        accepted_lane_p50_seconds=qa_lane_diagnosis._percentile(lane_times, 0.5) if lane_times else None,
        accepted_lane_p90_seconds=qa_lane_diagnosis._percentile(lane_times, 0.9) if lane_times else None,
        measured_jobs=len(costs), measured_cost_usd=spend, measured_correct_jobs=correct_jobs,
        cost_per_correct_usd=spend / correct_jobs if correct_jobs and spend is not None else None,
        fallbacks=sum(r.fallback for r in first), unallocated=sum(not r.allocated for r in first),
    )


def _ineligible(item: _Assignment, attempt: int | None) -> str | None:
    job = item.frozen
    if "attempt" in item.job and _positive_int(item.job["attempt"]) != attempt:
        return "conflicting-attempt"
    if job.scope == "none" and item.run.get("reason") == "qa-no-scenarios":
        return "no-scenarios"
    if job.assigned == "unknown" or job.scope not in QA_SCOPES or attempt is None:
        return "unknown-assignment"
    head = [a for a in job.attempts if a.kind == "head"]
    launched = any(a.accepted or a.launch_observed for a in head)
    if job.state == "cancelled":
        return "cancelled" if launched else "cancelled-before-launch"
    if job.state in ("open", "unknown"):
        return job.state
    if not launched:
        return "unknown-launch" if any(a.accepted is None for a in head) else "never-launched"
    return None


def _lane_duration(item: _Assignment, arm: str | None) -> tuple[float | None, str | None]:
    if arm == "shootout":
        return None, "shootout"
    head = [(lane, attempt) for lane, attempt in zip(item.lanes, item.frozen.attempts) if attempt.kind == "head"]
    if any(attempt.attempt > 1 for _, attempt in head):
        return None, "lane-retry"
    if len(head) != 1:
        return None, "multiple-head-lanes"
    ((lane, attempt),) = head
    if attempt.runner != item.frozen.assigned:
        return None, "fallback"
    if lane["finished_at"] is None:
        return None, "lane-open"
    return float(lane["finished_at"] - lane["started_at"]), None


def provider_report(
    *, until: datetime, limit: int, min_useful_effect: float, db: Path | None = None, fixture: Path | None = None,
    evidence: Sequence[ClassifiedRun] = (), truth: Sequence[ScenarioTruth] = (),
) -> ProviderReport:
    _minimum(min_useful_effect)
    snapshot, assignments, no_scenarios = _load(until, limit, db, fixture)
    cutoff = until.timestamp()
    audits = {}
    for audit in evidence:
        if audit.identity in audits and audit != audits[audit.identity]:
            raise ValueError("conflicting QA evidence")
        audits[audit.identity] = audit
    rulings = defaultdict(list)
    for ruling in truth:
        if math.isfinite(ruling.judged_at) and ruling.judged_at <= cutoff:
            rulings[ruling.identity].append(ruling)

    groups = defaultdict(list)
    strata = defaultdict(lambda: defaultdict(list))
    excluded: Counter[str] = Counter()
    lane_excluded: Counter[str] = Counter()
    if no_scenarios:
        excluded["no-scenarios"] += no_scenarios
    first_created_at = None
    for item in assignments:
        job = item.frozen
        candidate = candidate_from_rows(item.job, item.run)
        if reason := _ineligible(item, candidate.attempt):
            excluded[reason] += 1
            continue
        created_at = float(item.job["created_at"])
        if first_created_at is None or created_at < first_created_at:
            first_created_at = created_at
        proof = _inspect_candidate(candidate)
        retry = candidate.attempt != 1
        returned = job.result in ("PASS", "FAIL")
        valid, judgments, supported, gaps = False, {}, frozenset(), 0
        seconds = lane_seconds = None
        lane_retried = any(a.attempt > 1 and a.state == "reported" for a in job.attempts)
        if retry:
            excluded["retry"] += 1
        elif not returned:
            excluded[(job.result or job.state).lower()] += 1
        elif not proof.verifiable:
            excluded[proof.proof_error] += 1
        elif (identity := _run_identity(item, candidate)) is None:
            excluded["insufficient-identity"] += 1
        else:
            valid, judgments, supported, gaps = _judgments(item, candidate, audits.get(identity), rulings[identity])
            if lane_retried:
                excluded["lane-retry"] += 1
            else:
                excluded.update(label for label in judgments.values() if label in ("unscored", "unproven"))
                if gaps:
                    excluded["coverage_gap"] += gaps
            if valid:
                elapsed = item.run["finished_at"] - created_at
                if elapsed >= 0:
                    seconds = elapsed
                    lane_seconds, reason = _lane_duration(item, proof.arm)
                    if reason:
                        lane_excluded[reason] += 1
                else:
                    excluded["invalid-duration"] += 1

        cost = _measured_cost(item.usage, cutoff)
        if cost is None:
            excluded["unmeasured-cost"] += 1
        lost: Counter[str] = Counter()
        for lane in item.lanes:
            outcome = eval_lane_health._outcome(lane["state"], lane["reason"])
            if outcome in ("no-result", "missing-handover"):
                lost[outcome] += lane["finished_at"] - lane["started_at"]
        row = _Observation((job.project, job.pr_cluster), retry, returned, valid, judgments, supported, gaps,
                           seconds, lane_seconds, cost, lost, sum(a.attempt > 1 for a in job.attempts), lane_retried,
                           job.fallback, job.assignment_source == "allocation")
        groups[job.assigned].append(row)
        environment = _environment_version(item.detail)
        journeys = [case.fingerprint() for case in candidate.cases] if proof.case_bundle_hash else ["unknown"]
        for journey in journeys:
            strata[journey, job.scope, environment][job.assigned].append(row)

    def summarize(group, journey=None):
        return {provider: _metrics(rows, journey) for provider, rows in sorted(group.items())}

    journey_ids, version_ids = {}, {}
    breakdown = []
    for (journey, scope, version), group in sorted(strata.items()):
        journey_id = None if journey == "unknown" else journey_ids.setdefault(journey, len(journey_ids) + 1)
        version_id = None if version == "unknown" else version_ids.setdefault(version, len(version_ids) + 1)
        breakdown.append(Stratum(journey_id, scope, version_id, summarize(group, journey)))
    providers = summarize(groups)
    return ProviderReport(
        until=snapshot.until, limit=snapshot.limit, providers=providers, strata=tuple(breakdown),
        excluded=dict(sorted(excluded.items())), min_useful_effect=min_useful_effect,
        effects=_effects(providers, min_useful_effect), first_created_at=first_created_at,
        accepted_lane_excluded=dict(sorted(lane_excluded.items())),
    )
