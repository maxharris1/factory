from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import stat
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, TypeVar

from lib import epoch, eval_corpus, eval_route_trace, harnesses, review_cohort, review_worker
from lib.eval_review_inputs import Challenger, ReviewCandidate
from lib.experiment_shadow import ShadowOutcome
from lib.experiment_spec import (
    UNPINNED_VERSION_TOKENS, AssignmentSubject, ExperimentSpec, TrialLimits, _hash_unit_interval, allocation_key_for,
)
from lib.reviewer_trial import Assessment, ReviewAdapter, ReviewerTrial, ReviewRequest, _valid_cost
from lib.schema import MODEL_TOKEN

if TYPE_CHECKING:
    from scripts.route_trial_report import TrialSpec

_Worker = TypeVar("_Worker", review_worker.ReviewWorkerConfig, ReviewAdapter)


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _worker_prompt_sha256() -> str:
    prompt = [review_worker.build_review_prompt(""), review_worker.REVIEW_RESPONSE_SCHEMA]
    return hashlib.sha256(_canonical(prompt)).hexdigest()


@dataclass(frozen=True)
class PilotPlan:
    canonical: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.canonical).hexdigest()

    def _artifact(self) -> bytes:
        return _canonical({**json.loads(self.canonical), "plan_sha256": self.sha256}) + b"\n"

    def pin(self, directory: Path) -> None:
        directory.mkdir(mode=0o700)
        for name, data in (("plan.json", self._artifact()), ("ledger.jsonl", self.ledger_header())):
            fd = os.open(directory / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())

    def ledger_header(self) -> bytes:
        return _canonical({"event": "pin", "plan_sha256": self.sha256}) + b"\n"

    def summary(self) -> dict:
        plan = json.loads(self.canonical)
        return {
            "mode": "preview", "plan_sha256": self.sha256,
            "eligible": len(plan["cases"]), "excluded": len(plan["exclusions"]),
            "selected": sum(row["action"] == "would-run" for row in plan["cases"]),
            "cases": plan["cases"], "exclusions": plan["exclusions"],
        }

    def prepare_worker(
        self, *, directory: Path, case_id: str, config: _Worker,
        launch: bool = False, spare_capacity: bool = False,
    ) -> _Worker:
        if launch is not True or spare_capacity is not True:
            raise PermissionError("explicit launch and spare capacity required")
        if (directory / "plan.json").read_bytes() != self._artifact():
            raise PermissionError("pilot plan changed")
        plan = json.loads(self.canonical)
        if plan["worker_prompt_sha256"] != _worker_prompt_sha256():
            raise PermissionError("worker prompt changed")
        if not any(row["case_id"] == case_id and row["action"] == "would-run" for row in plan["cases"]):
            raise PermissionError("case outside the pinned sample")
        spec = plan["spec"]
        routes = {r["route"] for r in [spec["incumbent"], *spec["challengers"]]}
        if f"{config.harness}/{config.model.model_id}" not in routes or config.max_cost_usd != plan["max_cost_usd"]:
            raise PermissionError("worker differs from pinned model or ceiling")
        if config.reviewed is not True or config.isolated is not True:
            raise PermissionError("reviewed and isolated worker required")
        return config


def _comparison(spec: TrialSpec) -> dict[str, Challenger]:
    if (spec.project, spec.role, spec.risk, spec.work_type) != ("maxharris1/factory", "reviewer", "low", "feature"):
        raise ValueError("pilot requires low-risk Factory feature reviews")
    models = {}
    cursor = harnesses.find("cursor")
    for route in spec.routes:
        harness, _, model = route.route.partition("/")
        if not MODEL_TOKEN.fullmatch(model) or not cursor or cursor.family_for_model(model) != route.family:
            raise ValueError("expected a matching harness/model route")
        if any(v.lower() in UNPINNED_VERSION_TOKENS for v in (route.model_version, route.prompt_version)):
            raise ValueError("model and prompt versions must be pinned")
        models[harness] = Challenger(model)
    if len(spec.routes) != 2 or set(models) != {"claude", "codex"}:
        raise ValueError("pilot compares only Claude and Codex")
    return models


def _report_spec(spec: TrialSpec) -> dict:
    assert spec.shadow is not None
    incumbent, challenger = (asdict(route) for route in spec.routes)
    incumbent.pop("tier")
    for route in (incumbent, challenger):
        route["pinned_since"] = route["pinned_since"].isoformat()
    return {
        "project": spec.project, "role": spec.role, "risk": spec.risk, "work_type": spec.work_type,
        "decision_date": spec.decision_date.isoformat(), "minimum_gain": spec.minimum_gain,
        "independent_units": spec.independent_units, "maturity_days": spec.maturity_days,
        "max_interval_width": spec.max_interval_width, "min_version_age_days": spec.min_version_age_days,
        "max_drift": spec.max_drift, "rollback": spec.rollback, "mix": spec.mix,
        "safety": {"max_escape_rate": spec.max_escape_rate, "max_material_misses": spec.max_material_misses},
        "incumbent": incumbent, "challengers": [challenger], "salt": spec.salt,
        "simulation_units": spec.simulation_units, "shadow_experiment": spec.shadow.to_dict(),
    }


def _primaries(db: Path, project: str) -> dict[str, str]:
    with closing(eval_corpus._standalone_snapshot(db)) as connection:
        epoch.register(connection)
        first = connection.execute("""
            SELECT id, ticket_id FROM (
                SELECT id, ticket_id, epoch(created_at) AS started,
                       min(epoch(created_at)) OVER (PARTITION BY ticket_id) AS boundary
                FROM jobs WHERE lower(repo) = ? AND action = 'review'
            ) WHERE started = boundary
        """, (project,)).fetchall()
        jobs = eval_route_trace._jobs(connection, [job for job, _ in first])
    by_work = defaultdict(set)
    for job, ticket in first:
        executed = jobs[str(job)]["executed"] or {}
        by_work[f"{project}#{ticket}"].add(executed.get("harness"))
    return {work: next(iter(names)) for work, names in by_work.items() if names in ({"claude"}, {"codex"})}


def preview(
    spec: TrialSpec, *, db: Path, history: Path, checkout: Path, max_cost_usd: float,
    calibration: Sequence[AssignmentSubject] = (), since: str | None = None, until: str | None = None,
) -> PilotPlan:
    models = _comparison(spec)
    shadow = spec.shadow
    if shadow is None or shadow.mode != "shadow":
        raise ValueError("pilot requires a shadow experiment")
    rule = shadow.sample_rule
    if rule.sample_rate != 0.2 or not rule.salt.strip():
        raise ValueError("pilot requires a seeded 20% sample")
    budget = shadow.limits.max_budget_usd
    if not budget or isinstance(max_cost_usd, bool) or not math.isfinite(max_cost_usd) or not 0 < max_cost_usd <= budget:
        raise ValueError("a positive per-review ceiling within max_budget_usd is required")

    cohort = review_cohort.select_pilot_cohort(
        replace(shadow, sample_rule=replace(rule, sample_rate=1.0)),
        project=spec.project, db=db, history=history, checkout=checkout,
        challengers=models, calibration=calibration, since=since, until=until,
    )
    summary = cohort.summary()
    cases = summary["cases"]
    primaries = _primaries(db, spec.project)
    bindings = {}
    for row, pin in zip(cases, cohort.pins, strict=True):
        bucket = _hash_unit_interval(shadow.experiment_id, rule.salt, "sample", pin.allocation_key)
        if bucket >= rule.sample_rate:
            row.update(action="skip", reason="not_sampled")
        elif set(row["challengers"].values()) != {"eligible"}:
            row.update(action="skip", reason="challenger_ineligible")
        elif pin.work not in primaries:
            row.update(action="skip", reason="unknown_primary")
        else:
            row.update(action="would-run")
            bindings[pin.case_id] = {
                "allocation_sha256": hashlib.sha256(pin.allocation_key.encode()).hexdigest(),
                "primary_harness": primaries[pin.work],
            }
    return PilotPlan(_canonical({
        "format": "reviewer-pilot/1", "spec": _report_spec(spec),
        "worker_prompt_sha256": _worker_prompt_sha256(),
        "max_cost_usd": max_cost_usd, "window": {"since": since, "until": until},
        "cohort_sha256": summary["cohort_sha256"], "history_sha256": cohort.history_sha256,
        "cases": cases, "bindings": bindings, "exclusions": [asdict(row) for row in cohort.sample.excluded],
    }))


class PilotLedger:
    def __init__(self, stream: BinaryIO, plan: PilotPlan, limits: TrialLimits):
        self.stream = stream
        fcntl.flock(stream, fcntl.LOCK_EX)
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise PermissionError("private ledger required")
        if stream.readline() != plan.ledger_header():
            raise ValueError("ledger does not match pinned plan")
        pinned = json.loads(plan.canonical)
        self.bindings = pinned["bindings"]
        self.ceiling = Decimal(str(pinned["max_cost_usd"]))
        self.limits = limits
        self.budget = Decimal(str(limits.max_budget_usd))
        self.spent = Decimal(0)
        self.stopped = False
        self.first_reservation: float | None = None
        self.seen: set[str] = set()
        self.units: set[str] = set()
        self.pending: set[str] = set()
        self.counts: Counter[str] = Counter()
        for line in stream:
            try:
                event = json.loads(line)
                if line != _canonical(event) + b"\n":
                    raise ValueError("incomplete entry")
                self._apply(event)
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("invalid ledger entry") from exc

    def _apply(self, entry: dict) -> None:
        case, event = entry["case_id"], entry["event"]
        if self.stopped:
            raise ValueError("ledger continued after stop")
        if event == "reserve":
            unit = entry["allocation_sha256"]
            if unit != self.bindings[case]["allocation_sha256"] or case in self.seen or unit in self.units:
                raise ValueError("invalid reservation")
            self.seen.add(case)
            self.units.add(unit)
            self.pending.add(case)
            self.first_reservation = self.first_reservation or entry["at"]
            self.spent += self.ceiling
            return
        if case not in self.pending or event not in ("release", "settle", "stop"):
            raise ValueError("invalid ledger transition")
        self.pending.remove(case)
        if event == "release":
            self.spent -= self.ceiling
            return
        cost = entry["cost_usd"]
        if cost is not None and not _valid_cost(cost):
            raise ValueError("invalid ledger cost")
        charge = self.ceiling if cost is None else Decimal(str(cost))
        self.spent += charge - self.ceiling
        self.stopped = event == "stop" or self.spent > self.budget or charge > self.ceiling
        self.counts[entry["status"]] += 1

    def append(self, event: str, case_id: str, **fields) -> None:
        entry = {"event": event, "case_id": case_id, **fields}
        self._apply(entry)
        self.stream.write(_canonical(entry) + b"\n")
        self.stream.flush()
        os.fsync(self.stream.fileno())

    def refused(self, case_id: str) -> str | None:
        limits = self.limits
        if self.stopped:
            return "trial_stopped"
        if case_id in self.seen or self.bindings[case_id]["allocation_sha256"] in self.units:
            return "duplicate_case"
        if self.spent + self.ceiling > self.budget:
            return "budget_exhausted:max_budget_usd"
        used = sum(self.counts.values()) + len(self.pending)
        if used >= limits.max_units:
            return "budget_exhausted:max_units"
        if limits.max_shadow_samples is not None and used >= limits.max_shadow_samples:
            return "budget_exhausted:max_shadow_samples"
        if self.first_reservation is not None and time.time() - self.first_reservation >= limits.max_duration_days * 86400:
            return "budget_exhausted:max_duration_days"
        return None

    def summary(self, skips: Counter) -> dict:
        return {
            "mode": "run", "skips": dict(skips), "spent_usd": float(self.spent), "stopped": self.stopped,
            "completed": self.counts["recorded"], "failed": self.counts["error"],
            "incomplete": self.counts["timed_out"] + self.counts["interrupted"] + len(self.pending),
        }


def run(
    spec: TrialSpec, *, directory: Path, db: Path, history: Path, checkout: Path, max_cost_usd: float,
    adapters: Sequence[ReviewAdapter] = (), launch: bool = False, capacity: Callable[[], bool] = lambda: False,
    calibration: Sequence[AssignmentSubject] = (), since: str | None = None, until: str | None = None,
) -> dict:
    plan = preview(spec, db=db, history=history, checkout=checkout, max_cost_usd=max_cost_usd,
                   calibration=calibration, since=since, until=until)
    shadow = spec.shadow
    assert shadow is not None and shadow.limits.max_budget_usd is not None
    workers = {adapter.harness: adapter for adapter in adapters}
    summary = plan.summary()
    skips = Counter(row["reason"] for row in summary["exclusions"])
    candidates = {}
    fd = os.open(directory / "ledger.jsonl", os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
    with os.fdopen(fd, "r+b") as stream:
        ledger = PilotLedger(stream, plan, shadow.limits)
        if (directory / "plan.json").read_bytes() != plan._artifact():
            raise PermissionError("pilot plan changed")
        for row in summary["cases"]:
            case_id = row["case_id"]
            reason = row.get("reason") or ledger.refused(case_id)
            if reason:
                skips[reason] += 1
                continue
            if launch is not True:
                skips["launch_required"] += 1
                continue
            binding = ledger.bindings[case_id]
            primary = binding["primary_harness"]
            adapter = workers.get("claude" if primary == "codex" else "codex")
            if adapter is None or adapter.reviewed is not True or adapter.isolated is not True:
                skips["isolation_required"] += 1
                continue
            if not candidates:
                resolved = review_cohort._resolve(spec.project, db, history, checkout, since, until)
                candidates = {review_cohort._case_id(shadow, work): c for work, c in resolved.items()}
            candidate = candidates.get(case_id)
            if not isinstance(candidate, ReviewCandidate):
                raise ValueError("pilot candidate changed")
            key = allocation_key_for(shadow.allocation_unit, candidate.subject)
            if hashlib.sha256(key.encode()).hexdigest() != binding["allocation_sha256"]:
                raise ValueError("pilot allocation changed")
            spare = capacity()
            if spare is not True:
                skips["no_spare_capacity"] += 1
                continue
            plan.prepare_worker(directory=directory, case_id=case_id, launch=launch, spare_capacity=spare, config=adapter)
            remaining = replace(shadow.limits, max_budget_usd=float(ledger.budget - ledger.spent))
            ledger.append("reserve", case_id, allocation_sha256=binding["allocation_sha256"], at=time.time())
            outcome, cost, breach = _review(replace(shadow, limits=remaining), candidate, primary, row, adapter)
            if outcome.status == "skipped":
                skips[outcome.reason] += 1
                ledger.append("release", case_id, reason=outcome.reason)
            else:
                ledger.append("stop" if breach else "settle", case_id, status=outcome.status,
                              reason=breach or outcome.reason, record=outcome.record, cost_usd=cost)
        return {**ledger.summary(skips), "plan_sha256": plan.sha256}


def _review(
    shadow: ExperimentSpec, candidate: ReviewCandidate, primary: str, row: dict, adapter: ReviewAdapter,
) -> tuple[ShadowOutcome, float | None, str | None]:
    cost = None
    breach = None
    active = False

    def checked(request: ReviewRequest) -> Assessment:
        nonlocal cost, breach, active
        if hashlib.sha256(request.payload.encode()).hexdigest() != row["input_sha256"]:
            breach = "input_changed"
            raise ValueError(breach)
        active = True
        try:
            answer = adapter.review(request)
            if answer.cost_usd is not None:
                if not _valid_cost(answer.cost_usd):
                    breach = "invalid_cost"
                elif answer.cost_usd > request.max_cost_usd:
                    cost = answer.cost_usd
                    breach = "cost_ceiling_exceeded"
            return answer
        finally:
            active = False

    trial = ReviewerTrial(shadow, replace(adapter, review=checked))
    try:
        outcome = trial.submit(candidate, primary_harness=primary, spare_capacity=True).result()
    finally:
        trial.close()
    if outcome.record:
        cost = outcome.record["cost_usd"]
    return outcome, cost, "worker_still_running" if active else breach
