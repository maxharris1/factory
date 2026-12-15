from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

from lib import qa_capabilities as caps
from lib.factory_md import QA_RUNNERS, QaConfig
from lib.qa_capabilities import INAPPLICABLE, MEASURED, UNAVAILABLE, Capability
from lib.qa_env import DEFAULT_STATE_REL, _expand_path, _home_dir, default_orch_db
from lib.qa_observations import DETAIL_CAP, Observations, ProbeJob
from lib.qa_runners import claude_cloud, cursor_cloud, local_docker
from lib.redact import redact

ManifestOrigin = Literal["dispatched", "rehearsal"]
MANIFEST_ORIGINS = get_args(ManifestOrigin)
COMPARABLE_RECEIPT_KEYS = ("complete", "parity", "capabilities", "untestable", "missing_optional")
_KNOWN_CAPABILITIES = frozenset({caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS})
_PROBE_JOB_BUILDERS = {
    local_docker.RUNNER_NAME: local_docker.local_probe_job,
    claude_cloud.RUNNER_NAME: claude_cloud.claude_probe_job,
    cursor_cloud.RUNNER_NAME: cursor_cloud.cursor_probe_job,
}


def _clean(text: str, *, cap: int | None = None) -> str:
    cleaned = " ".join(redact(text).split())
    return cleaned if cap is None else cleaned[:cap]


@dataclass(frozen=True)
class OptionalProbe:
    name: str
    status: str
    detail: str = ""


@dataclass(frozen=True)
class ClaimRequirement:
    claim: str
    capabilities: tuple[str, ...]


@dataclass(frozen=True)
class UntestableClaim:
    claim: str
    missing: tuple[Capability, ...]

    @property
    def reason(self) -> str:
        parts = []
        for cap in self.missing:
            piece = f"{cap.name} ({cap.status})"
            detail = _clean(cap.detail, cap=DETAIL_CAP)
            if detail:
                piece = f"{piece}: {detail}"
            remedy = _clean(cap.remedy) if cap.remedy else ""
            if remedy:
                piece = f"{piece} [remedy: {remedy}]"
            parts.append(piece)
        return f"{self.claim} cannot be tested: {'; '.join(parts)}"


@dataclass(frozen=True)
class ScratchResources:
    lane: str
    run_id: str
    paths: tuple[str, ...]


def valid_scratch_path(raw: object, lane: str) -> bool:
    if not isinstance(raw, str) or "\x00" in raw:
        return False
    path = Path(raw)
    return path.is_absolute() and ".." not in path.parts and lane in path.parts[1:]


def _check_scratch(scratch: ScratchResources, lane: str, run_id: str) -> None:
    if (scratch.lane, scratch.run_id) != (lane, run_id):
        raise ValueError("scratch belongs to another lane or run")
    if not scratch.paths or not all(valid_scratch_path(path, lane) for path in scratch.paths):
        raise ValueError("expected absolute scratch paths scoped to the lane")


@dataclass(frozen=True)
class EnvironmentManifest:
    runner: str
    lane: str
    run_id: str
    capabilities: tuple[Capability, ...]
    optional: tuple[OptionalProbe, ...]
    untestable: tuple[UntestableClaim, ...]
    complete: bool
    diagnostics: tuple[str, ...]
    origin: ManifestOrigin = "rehearsal"
    scratch: ScratchResources | None = None

    @property
    def missing_optional(self) -> tuple[OptionalProbe, ...]:
        return tuple(probe for probe in self.optional if probe.status not in (MEASURED, INAPPLICABLE))

    @property
    def parity(self) -> bool:
        if not self.complete or self.untestable:
            return False
        optional_names = {probe.name for probe in self.optional}
        return all(
            cap.status == MEASURED
            for cap in self.capabilities
            if cap.name not in optional_names and cap.status != INAPPLICABLE
        )

    def _summary(self) -> dict[str, object]:
        return {
            "origin": self.origin,
            "lane": self.lane,
            "run_id": self.run_id,
            "complete": self.complete,
            "parity": self.parity,
            "capabilities": {cap.name: cap.status for cap in self.capabilities},
            "missing_optional": {probe.name: probe.status for probe in self.missing_optional},
        }

    def lane_view(self) -> dict[str, object]:
        return {
            **self._summary(),
            "untestable": {item.claim: [cap.name for cap in item.missing] for item in self.untestable},
            "scratch": list(self.scratch.paths) if self.scratch else [],
        }

    def receipt(self) -> dict[str, object]:
        return {
            **self._summary(),
            "runner": self.runner,
            "untestable": {
                item.claim: {cap.name: cap.status for cap in item.missing} for item in self.untestable
            },
            "explanations": {item.claim: item.reason for item in self.untestable},
        }


def production_state_dirs(env: Mapping[str, str] | None, queue_db: Path | None) -> set[Path]:
    env = os.environ if env is None else env
    databases = {
        _expand_path(default_orch_db(env), env),
        _home_dir(env) / DEFAULT_STATE_REL / "orch.db",
        Path.home() / DEFAULT_STATE_REL / "orch.db",
    }
    if env.get("ORCH_DB"):
        databases.add(_expand_path(env["ORCH_DB"], env))
    if queue_db is not None:
        databases.add(queue_db)

    roots = {Path("/srv/orch")}
    for db in databases:
        roots.update((db.parent, db.resolve().parent))
    return {path for root in roots for path in (Path(os.path.abspath(root)), root.resolve())}


def overlaps_production_state(path: Path, state_dirs: set[Path]) -> bool:
    return any(
        candidate.is_relative_to(root) or root.is_relative_to(candidate)
        for candidate in (path, path.resolve()) for root in state_dirs
    )


def scope_for_lane(
    manifest: EnvironmentManifest, *, lane: str, run_id: str, runner: str, origin: ManifestOrigin,
    env: Mapping[str, str] | None = None, queue_db: Path | None = None,
) -> EnvironmentManifest:
    if (manifest.lane, manifest.run_id, manifest.runner) != (lane, run_id, runner):
        raise ValueError("manifest belongs to another lane, run or runner")
    if origin not in MANIFEST_ORIGINS or manifest.origin != origin:
        raise ValueError("manifest origin does not match the lane")
    if manifest.scratch is None:
        raise ValueError("manifest has no scratch resources")
    _check_scratch(manifest.scratch, lane, run_id)
    state_dirs = production_state_dirs(env, queue_db)
    for raw in manifest.scratch.paths:
        path = Path(raw)
        if lane not in path.resolve().parts or overlaps_production_state(path, state_dirs):
            raise ValueError("scratch path leaves the lane or overlaps production state")
    return manifest


def probe_job_for(runner: str, qa: QaConfig, lane: str, run_id: str, *, browser: bool) -> ProbeJob:
    builder = _PROBE_JOB_BUILDERS.get(runner)
    if runner not in QA_RUNNERS or builder is None:
        raise ValueError(f"unknown QA runner {runner!r}; expected one of {', '.join(QA_RUNNERS)}")
    return builder(qa, lane, run_id, browser=browser)


def _browser_optional_probes(browser_reports: Sequence[Mapping[str, object]]) -> tuple[OptionalProbe, ...]:
    signals: dict[str, bool] = {}
    for report in browser_reports:
        inst = report.get("instrumentation")
        if isinstance(inst, Mapping):
            for signal in inst:
                if type(signal) is str and signal not in signals:
                    signals[signal] = True
    for report in browser_reports:
        inst = report.get("instrumentation")
        for signal in signals:
            if not isinstance(inst, Mapping) or inst.get(signal) != MEASURED:
                signals[signal] = False
    return tuple(
        OptionalProbe(
            name=f"browser:{signal}",
            status=MEASURED if ok else UNAVAILABLE,
            detail="" if ok else _clean(f"browser {signal} listener unavailable", cap=DETAIL_CAP),
        )
        for signal, ok in signals.items()
    )


def _require_capability(name: object, by_name: Mapping[str, Capability], label: str) -> Capability:
    if type(name) is not str or name not in _KNOWN_CAPABILITIES:
        raise ValueError(f"unknown {label} {name!r}")
    if name not in by_name:
        raise ValueError(f"{label} {name!r} missing from observations")
    return by_name[name]


def build_manifest(
    job: ProbeJob,
    observations: Observations,
    claims: Sequence[ClaimRequirement],
    *,
    optional: Iterable[str] = (),
    origin: ManifestOrigin = "rehearsal",
    scratch: ScratchResources | None = None,
) -> EnvironmentManifest:
    if job.runner not in QA_RUNNERS:
        raise ValueError(f"unknown QA runner {job.runner!r}; expected one of {', '.join(QA_RUNNERS)}")
    if origin not in MANIFEST_ORIGINS:
        raise ValueError("unknown manifest origin")
    if scratch is not None:
        _check_scratch(scratch, job.lane, job.run_id)

    by_name: dict[str, Capability] = {}
    for cap in observations.capabilities:
        if cap.name not in _KNOWN_CAPABILITIES:
            raise ValueError(f"unknown QA capability {cap.name!r}")
        if cap.name in by_name:
            raise ValueError(f"duplicate QA capability {cap.name!r} in observations")
        by_name[cap.name] = Capability(
            cap.name,
            cap.status,
            _clean(cap.detail, cap=DETAIL_CAP),
            None if cap.remedy is None else _clean(cap.remedy),
        )

    optional_caps: dict[str, Capability] = {}
    for name in optional:
        optional_caps.setdefault(name, _require_capability(name, by_name, "optional QA capability"))

    seen_claims: set[str] = set()
    untestable: list[UntestableClaim] = []
    for req in claims:
        if type(req.claim) is not str or not req.claim.strip():
            raise ValueError("claim name must be a non-empty string")
        if req.claim in seen_claims:
            raise ValueError(f"duplicate claim {req.claim!r}")
        if not req.capabilities:
            raise ValueError(f"claim {req.claim!r} must declare at least one capability")
        seen_claims.add(req.claim)
        missing: list[Capability] = []
        for cap_name in dict.fromkeys(req.capabilities):
            cap = _require_capability(cap_name, by_name, f"QA capability in claim {req.claim!r}")
            if cap.name in optional_caps:
                raise ValueError(f"capability {cap.name!r} cannot be both optional and required by {req.claim!r}")
            if cap.status != MEASURED:
                missing.append(cap)
        if missing:
            untestable.append(UntestableClaim(req.claim, tuple(missing)))

    optional_probes = tuple(
        OptionalProbe(cap.name, cap.status, cap.detail) for cap in optional_caps.values()
    ) + _browser_optional_probes(observations.browser)
    return EnvironmentManifest(
        runner=job.runner,
        lane=job.lane,
        run_id=job.run_id,
        origin=origin,
        scratch=scratch,
        capabilities=tuple(by_name.values()),
        optional=optional_probes,
        untestable=tuple(untestable),
        complete=observations.complete,
        diagnostics=tuple(_clean(diag, cap=DETAIL_CAP) for diag in observations.diagnostics),
    )
