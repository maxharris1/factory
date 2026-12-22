"""Offline readout of which QA prerequisite failed for one project, from supplied redacted observations.

Replays the worker circuit (`qa_cloud._runner_failed`), usage-limit backoff and launch progress.
Read-only: never writes, launches or reads a provider.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from typing import Literal, get_args

from lib.factory_md import QA_MIX_RUNNERS, QA_RUNNERS
from lib.qa_cloud import BACKOFF_SECONDS, CIRCUIT_BACKOFF_SECONDS, CIRCUIT_THRESHOLD, UNRESOLVED_LAUNCH_PAUSE
from lib.qa_lane_progress import LAUNCH_FAILURE_PHASE, LaunchFailureClass, Milestone
from lib.qa_runners.claude_cloud import ProjectSetupFailure

Scope = Literal["project", "shared", "both", "none", "unknown"]
PauseCause = Literal[
    "environment-unmapped", "base-missing", "workspace-refused", "launch-unresolved", "untagged-failure", "unknown",
]
UnknownReason = Literal["no-history", "window-overwritten"]
LimitKind = Literal["monthly-usage", "rate-limit", "unclassified"]
ResetWindow = Literal["five-hour", "weekly", "monthly"]
AccountScope = Literal["shared", "runner"]
LimitSource = Literal["provider-usage", "error-text"]
Outcome = Literal["pass", "fail", "blocked"]
Proof = Literal["current", "recorded-only", "no"]
Binding = Literal["same", "changed", "unknown"]

TRUSTED_LIMIT_SOURCES: frozenset[str] = frozenset({"provider-usage"})
SUPPORTED_RUNNERS: frozenset[str] = frozenset(QA_RUNNERS) | frozenset(QA_MIX_RUNNERS)


@dataclass(frozen=True)
class RunEnd:
    """A QA run the worker counted against (repo, runner): BLOCKED is a failure, any other result recovers."""

    at: float
    repo: str
    runner: str
    blocked: bool
    setup_failure: ProjectSetupFailure | Literal["launch-unresolved"] | None = None
    outage: bool = False


@dataclass(frozen=True)
class PersistedPause:
    """The qa_runner_failures row (failures None when absent) and qa_runner_backoff row read at observed_at."""

    observed_at: float
    repo: str
    runner: str
    failures: int | None
    setup_failure: str | None
    paused_until: float | None
    backoff_until: float | None


@dataclass(frozen=True)
class LimitRefusal:
    at: float
    runner: str
    kind: LimitKind
    source: LimitSource = "error-text"
    reset_at: float | None = None
    reset_window: ResetWindow | None = None
    account: AccountScope | None = None


@dataclass(frozen=True)
class Launch:
    """One lane launch on the runner that actually took it. `binding` and `run` are opaque references."""

    at: float
    repo: str
    runner: str
    binding: str | None
    failure: LaunchFailureClass | None = None
    setup_failure: ProjectSetupFailure | None = None
    reached: Milestone | None = None
    outcome: Outcome | None = None
    run: str | None = None


@dataclass(frozen=True)
class Report:
    """A posted QA report. It is not a launch receipt; `run` names the launch it reports on, when known."""

    at: float
    repo: str
    runner: str
    outcome: Outcome
    run: str | None = None


@dataclass(frozen=True)
class Evidence:
    configured: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    bindings: Mapping[tuple[str, str], str] = field(default_factory=dict)
    runs: tuple[RunEnd, ...] = ()
    persisted: tuple[PersistedPause, ...] = ()
    limits: tuple[LimitRefusal, ...] = ()
    launches: tuple[Launch, ...] = ()
    reports: tuple[Report, ...] = ()
    complete_from: float | None = None


@dataclass(frozen=True)
class PauseReadout:
    scope: Scope
    cause: PauseCause | None
    project_until: float | None
    shared_until: float | None
    source: Literal["persisted", "replay", "none"]
    unknown: UnknownReason | None = None


@dataclass(frozen=True)
class LimitReadout:
    kind: LimitKind | Literal["none"]
    retry_at: float | None
    reset_at: float | Literal["unknown"] | None
    reset_window: ResetWindow | Literal["unknown"] | None
    account: AccountScope | Literal["unknown"] | None
    capped: Literal["yes", "unknown"] | None


@dataclass(frozen=True)
class ServiceReadout:
    configured: bool
    eligible: Literal["yes", "no", "unknown"]
    refused_before_submission: str | None
    accepted: bool
    accepted_without_boot: bool
    proved: Proof
    proved_at: float | None
    refusal_open: bool
    binding: Binding
    reports_without_receipt: int | Literal["unknown"]


_UNKNOWN_PAUSE = {"scope": "unknown", "cause": None, "project_until": None, "shared_until": None}
_PROJECT_PAUSE_TAGS: frozenset[str] = frozenset(ProjectSetupFailure) | frozenset({UNRESOLVED_LAUNCH_PAUSE})


def _setup_cause(tag: str | None) -> PauseCause:
    return tag if tag in _PROJECT_PAUSE_TAGS else "unknown"


def _same_pause_family(existing: str | None, incoming: str | None) -> str | None:
    if (
        existing is not None
        and incoming is not None
        and (existing == UNRESOLVED_LAUNCH_PAUSE) == (incoming == UNRESOLVED_LAUNCH_PAUSE)
    ):
        return incoming
    return None


def _scope(project_until: float | None, shared_until: float | None, cutoff: float) -> Scope:
    project = project_until is not None and project_until > cutoff
    shared = shared_until is not None and shared_until > cutoff
    return "both" if project and shared else "project" if project else "shared" if shared else "none"


def _from_persisted(row: PersistedPause, runs: Sequence[RunEnd], cutoff: float) -> PauseReadout:
    if row.observed_at > cutoff:
        rewritten = any(cutoff < run.at <= row.observed_at and run.runner == row.runner for run in runs)
        project_held = (
            row.setup_failure is not None and row.paused_until is not None
            and row.paused_until - CIRCUIT_BACKOFF_SECONDS <= cutoff < row.paused_until
        )
        backoff_kept = row.backoff_until is None or row.backoff_until - BACKOFF_SECONDS <= cutoff
        if rewritten or not project_held or not backoff_kept:
            return PauseReadout(**_UNKNOWN_PAUSE, source="persisted", unknown="window-overwritten")
    project_until = row.paused_until if row.setup_failure is not None else None
    scope = _scope(project_until, row.backoff_until, cutoff)
    if scope == "project" or scope == "both":
        cause: PauseCause | None = _setup_cause(row.setup_failure)
    elif scope == "shared":
        own = row.failures is not None and row.failures >= CIRCUIT_THRESHOLD and row.setup_failure is None
        cause = "untagged-failure" if own else "unknown"
    else:
        cause = None
    return PauseReadout(scope, cause, project_until, row.backoff_until, "persisted")


def _replay(
    runs: Iterable[RunEnd], repo: str, runner: str, cutoff: float, seeds: Mapping[str, PersistedPause],
) -> PauseReadout:
    streaks: dict[str, tuple[int, str | None]] = {
        key: (row.failures, row.setup_failure) for key, row in seeds.items() if row.failures is not None
    }
    seed = seeds.get(repo)
    project_until = seed.paused_until if seed is not None and seed.setup_failure is not None else None
    shared_until: float | None = None
    for run in sorted(
        (r for r in runs if r.runner == runner and r.at <= cutoff
         and (r.repo.lower() not in seeds or r.at > seeds[r.repo.lower()].observed_at)),
        key=lambda r: r.at,
    ):
        key = run.repo.lower()
        if run.outage:
            shared_until = max(shared_until or 0.0, run.at + BACKOFF_SECONDS)
        if not run.blocked:
            streaks.pop(key, None)
            if key == repo:
                project_until = None
            continue
        failures, tag = streaks.get(key, (0, run.setup_failure))
        tag = _same_pause_family(tag, run.setup_failure)
        streaks[key] = (failures + 1, tag)
        if key == repo:
            project_until = None
        if failures + 1 < CIRCUIT_THRESHOLD:
            continue
        until = run.at + CIRCUIT_BACKOFF_SECONDS
        if tag is None:
            shared_until = max(shared_until or 0.0, until)
        elif key == repo:
            project_until = until
    failures, tag = streaks.get(repo, (0, None))
    scope = _scope(project_until, shared_until, cutoff)
    if scope == "project" or scope == "both":
        cause: PauseCause | None = _setup_cause(tag)
    elif scope == "shared":
        cause = "untagged-failure" if failures >= CIRCUIT_THRESHOLD and tag is None else "unknown"
    else:
        cause = None
    return PauseReadout(scope, cause, project_until, shared_until, "replay")


def _shared_seen(persisted: Iterable[PersistedPause], runner: str, cutoff: float) -> float | None:
    """The runner's backoff row is shared by every project and only ever extended, so a read by cutoff still holds."""
    return max(
        (row.backoff_until for row in persisted
         if row.runner == runner and row.observed_at <= cutoff and row.backoff_until is not None),
        default=None,
    )


def _with_shared(read: PauseReadout, shared: float | None, cutoff: float) -> PauseReadout:
    if shared is None or (read.shared_until is not None and read.shared_until >= shared):
        return read
    if read.scope == "unknown":
        return replace(read, shared_until=shared)
    scope = _scope(read.project_until, shared, cutoff)
    cause = read.cause if read.scope != "none" else "unknown" if scope == "shared" else None
    return replace(read, scope=scope, cause=cause, shared_until=shared)


def pause_scope(evidence: Evidence, repo: str, runner: str, cutoff: float) -> PauseReadout:
    """Which pause holds (repo, runner) at cutoff. A persisted read wins over a replay.

    A persisted read taken after cutoff speaks for cutoff only when it shows a pause written by then
    and no supplied run end could have rewritten it since. A replay needs `complete_from`, and starts each
    project from its latest persisted read inside the complete history. Shared backoff is read per runner.
    """
    repo = repo.lower()
    shared = _shared_seen(evidence.persisted, runner, cutoff)
    rows = sorted(
        (row for row in evidence.persisted if row.repo.lower() == repo and row.runner == runner
         and row.observed_at >= cutoff),
        key=lambda row: row.observed_at,
    )
    if rows:
        return _with_shared(_from_persisted(rows[0], evidence.runs, cutoff), shared, cutoff)
    complete_from = evidence.complete_from
    if complete_from is None or complete_from > cutoff:
        return _with_shared(PauseReadout(**_UNKNOWN_PAUSE, source="none", unknown="no-history"), shared, cutoff)
    seeds = {
        row.repo.lower(): row
        for row in sorted(evidence.persisted, key=lambda row: row.observed_at)
        if row.runner == runner and complete_from <= row.observed_at <= cutoff
    }
    runs = [run for run in evidence.runs if run.at >= complete_from]
    return _with_shared(_replay(runs, repo, runner, cutoff, seeds), shared, cutoff)


def limit_readout(evidence: Evidence, runner: str, cutoff: float) -> LimitReadout:
    """Usage refusals on runner. The retry time comes from the latest refusal and is never a provider reset.

    A trusted cap whose reset is still ahead holds until then: a later refusal is no evidence that it ended.
    """
    seen = [limit for limit in evidence.limits if limit.runner == runner and limit.at <= cutoff]
    if not seen:
        return LimitReadout("none", None, None, None, None, None)
    latest = max(seen, key=lambda limit: limit.at)
    retry_at = latest.at + BACKOFF_SECONDS
    active = [
        limit for limit in seen
        if limit.source in TRUSTED_LIMIT_SOURCES and limit.reset_at is not None and limit.reset_at > cutoff
    ]
    cap = max(active, key=lambda limit: limit.at) if active else latest
    if cap.source not in TRUSTED_LIMIT_SOURCES:
        return LimitReadout(cap.kind, retry_at, "unknown", "unknown", "unknown", "unknown")
    return LimitReadout(
        cap.kind,
        retry_at,
        "unknown" if cap.reset_at is None else cap.reset_at,
        cap.reset_window or "unknown",
        cap.account or "unknown",
        "yes" if cap in active else "unknown",
    )


def _refused_before_submission(launch: Launch) -> bool:
    return launch.failure is not None and LAUNCH_FAILURE_PHASE[launch.failure] == "pre-invocation"


def _accepted(launch: Launch) -> bool:
    return launch.failure is None and launch.reached is not None and launch.reached >= Milestone.RUNNER_ACCEPTED


def _proved(launch: Launch) -> bool:
    return _accepted(launch) and launch.outcome in ("pass", "fail")


def _has_receipt(report: Report, accepted: Sequence[Launch]) -> bool | None:
    """Whether an accepted launch backs the report; None when the association cannot be established."""
    if report.run is not None and any(launch.run == report.run for launch in accepted):
        return True
    if any(launch.at <= report.at and (report.run is None or launch.run is None) for launch in accepted):
        return None
    return False


def service_readout(
    evidence: Evidence, repo: str, runner: str, cutoff: float,
    pause: PauseReadout | None = None, limit: LimitReadout | None = None,
) -> ServiceReadout:
    """Configured, eligible, refused, accepted and proved service for one project on its actual runner.

    Only this project's launches on this runner count. Each refusal stays open until a later proof on its own
    binding, and a proof stands for the current checkout only when that binding is unchanged.
    """
    repo = repo.lower()
    pause = pause or pause_scope(evidence, repo, runner, cutoff)
    limit = limit or limit_readout(evidence, runner, cutoff)
    configured = runner in dict(evidence.configured).get(repo, ())
    current = dict(evidence.bindings).get((repo, runner))
    launches = sorted(
        (launch for launch in evidence.launches
         if launch.repo.lower() == repo and launch.runner == runner and launch.at <= cutoff),
        key=lambda launch: launch.at,
    )
    refusals = [launch for launch in launches if _refused_before_submission(launch)]
    proofs = [launch for launch in launches if _proved(launch)]
    last_refusal = refusals[-1] if refusals else None
    last_proof = proofs[-1] if proofs else None
    refusal_open = any(
        refusal.binding is None
        or not any(proof.at > refusal.at and proof.binding == refusal.binding for proof in proofs)
        for refusal in refusals
    )
    if last_proof is None:
        proved: Proof = "no"
    elif current is not None and last_proof.binding == current:
        proved = "current"
    else:
        proved = "recorded-only"
    recorded = launches[-1].binding if launches else None
    binding: Binding = (
        "unknown" if current is None or recorded is None else "same" if recorded == current else "changed"
    )
    held = any(until is not None and until > cutoff for until in (pause.project_until, pause.shared_until))
    if held or limit.capped == "yes" or (limit.retry_at or 0.0) > cutoff:
        eligible: Literal["yes", "no", "unknown"] = "no"
    elif pause.scope == "unknown":
        eligible = "unknown"
    elif pause.scope != "none":
        eligible = "no"
    else:
        eligible = "yes"
    accepted = [launch for launch in launches if _accepted(launch)]
    receipts = [
        _has_receipt(report, accepted) for report in evidence.reports
        if report.repo.lower() == repo and report.runner == runner and report.at <= cutoff
    ]
    return ServiceReadout(
        configured=configured,
        eligible=eligible if configured else "no",
        refused_before_submission=(
            None if last_refusal is None
            else str(last_refusal.setup_failure or last_refusal.failure)
        ),
        accepted=bool(accepted),
        accepted_without_boot=any((launch.reached or 0) < Milestone.BOOT_STARTED for launch in accepted),
        proved=proved,
        proved_at=last_proof.at if last_proof is not None else None,
        refusal_open=refusal_open,
        binding=binding,
        reports_without_receipt="unknown" if None in receipts else receipts.count(False),
    )


_BOUNDED: frozenset[str] = frozenset(
    value
    for kind in (Scope, PauseCause, UnknownReason, LimitKind, ResetWindow, AccountScope, Proof, Binding)
    for value in get_args(kind)
) | frozenset({"persisted", "replay", "none", "yes", "no"}) | frozenset(ProjectSetupFailure) | frozenset(
    LaunchFailureClass
)


def _bounded(section: object, name: str) -> dict:
    values = asdict(section)
    if any(isinstance(value, str) and value not in _BOUNDED for value in values.values()):
        raise ValueError(f"{name} has an unbounded value")
    return values


def readout(evidence: Evidence, repo: str, cutoff: float) -> dict:
    """Per configured runner: pause, usage limit and service ladder. Only bounded values are emitted."""
    repo = repo.lower()
    runners: dict[str, dict] = {}
    for runner in map(_runner, dict(evidence.configured).get(repo, ())):
        pause = pause_scope(evidence, repo, runner, cutoff)
        limit = limit_readout(evidence, runner, cutoff)
        service = service_readout(evidence, repo, runner, cutoff, pause, limit)
        runners[runner] = {
            "pause": _bounded(pause, "pause"), "limit": _bounded(limit, "limit"),
            "service": _bounded(service, "service"),
        }
    return {"cutoff": cutoff, "runners": runners}


def _choice(value: object, allowed: Iterable[str], name: str) -> str:
    if not isinstance(value, str) or value not in set(allowed):
        raise ValueError(f"{name} is not a known value")
    return value


def _time(value: object, name: str) -> float:
    if type(value) not in (int, float) or value != value or value in (float("inf"), float("-inf")):
        raise ValueError(f"{name} is not a finite time")
    return float(value)


def _optional(value: object, parse, *args):
    return None if value is None else parse(value, *args)


def _record(raw: object, allowed: set[str], name: str) -> Mapping:
    if not isinstance(raw, Mapping) or not set(raw) <= allowed:
        raise ValueError(f"{name} has unknown fields")
    return raw


def _flag(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} is not a flag")
    return value


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} is not text")
    return value


def _runner(value: object) -> str:
    return _choice(value, SUPPORTED_RUNNERS, "runner")


_SETUP = [tag.value for tag in ProjectSetupFailure]
_PAUSE_TAGS = (*_SETUP, UNRESOLVED_LAUNCH_PAUSE)
_FAILURE = [failure.value for failure in LaunchFailureClass]


def _pause_tag(value: object) -> ProjectSetupFailure | str:
    tag = _choice(value, _PAUSE_TAGS, "setup_failure")
    return UNRESOLVED_LAUNCH_PAUSE if tag == UNRESOLVED_LAUNCH_PAUSE else ProjectSetupFailure(tag)


def load_evidence(payload: Mapping) -> Evidence:
    """Parse supplied observations. Every free-text field is refused, so no raw message can be carried."""
    data = _record(
        payload, {"configured", "bindings", "runs", "persisted", "limits", "launches", "reports", "complete_from"},
        "evidence",
    )
    configured = {
        _text(repo, "repo").lower(): tuple(_runner(runner) for runner in runners)
        for repo, runners in dict(data.get("configured", {})).items()
    }
    bindings = {}
    for item in data.get("bindings", ()):
        row = _record(item, {"repo", "runner", "binding"}, "binding")
        key = (_text(row["repo"], "repo").lower(), _runner(row["runner"]))
        bindings[key] = _text(row["binding"], "binding")
    runs = tuple(
        RunEnd(
            _time(row["at"], "at"), _text(row["repo"], "repo"), _runner(row["runner"]),
            _flag(row["blocked"], "blocked"),
            _optional(row.get("setup_failure"), _pause_tag),
            _flag(row.get("outage", False), "outage"),
        )
        for row in (_record(item, {"at", "repo", "runner", "blocked", "setup_failure", "outage"}, "run")
                    for item in data.get("runs", ()))
    )
    persisted = tuple(
        PersistedPause(
            _time(row["observed_at"], "observed_at"), _text(row["repo"], "repo"), _runner(row["runner"]),
            _optional(row.get("failures"), lambda v: int(_time(v, "failures"))),
            _optional(row.get("setup_failure"), _choice, _PAUSE_TAGS, "setup_failure"),
            _optional(row.get("paused_until"), _time, "paused_until"),
            _optional(row.get("backoff_until"), _time, "backoff_until"),
        )
        for row in (_record(item, {f.name for f in fields(PersistedPause)}, "persisted")
                    for item in data.get("persisted", ()))
    )
    limits = tuple(
        LimitRefusal(
            _time(row["at"], "at"), _runner(row["runner"]),
            _choice(row["kind"], get_args(LimitKind), "kind"),
            _choice(row.get("source", "error-text"), get_args(LimitSource), "source"),
            _optional(row.get("reset_at"), _time, "reset_at"),
            _optional(row.get("reset_window"), _choice, get_args(ResetWindow), "reset_window"),
            _optional(row.get("account"), _choice, get_args(AccountScope), "account"),
        )
        for row in (_record(item, {f.name for f in fields(LimitRefusal)}, "limit") for item in data.get("limits", ()))
    )
    launches = tuple(
        Launch(
            _time(row["at"], "at"), _text(row["repo"], "repo"), _runner(row["runner"]),
            _optional(row.get("binding"), _text, "binding"),
            _optional(row.get("failure"), lambda v: LaunchFailureClass(_choice(v, _FAILURE, "failure"))),
            _optional(row.get("setup_failure"), lambda v: ProjectSetupFailure(_choice(v, _SETUP, "setup_failure"))),
            _optional(row.get("reached"), lambda v: Milestone[_choice(v, Milestone.__members__, "reached")]),
            _optional(row.get("outcome"), _choice, get_args(Outcome), "outcome"),
            _optional(row.get("run"), _text, "run"),
        )
        for row in (_record(item, {f.name for f in fields(Launch)}, "launch") for item in data.get("launches", ()))
    )
    reports = tuple(
        Report(
            _time(row["at"], "at"), _text(row["repo"], "repo"), _runner(row["runner"]),
            _choice(row["outcome"], get_args(Outcome), "outcome"),
            _optional(row.get("run"), _text, "run"),
        )
        for row in (_record(item, {f.name for f in fields(Report)}, "report") for item in data.get("reports", ()))
    )
    return Evidence(
        configured, bindings, runs, persisted, limits, launches, reports,
        _optional(data.get("complete_from"), _time, "complete_from"),
    )
