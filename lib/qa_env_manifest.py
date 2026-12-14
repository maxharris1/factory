from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from lib import qa_capabilities as caps
from lib.factory_md import QA_RUNNERS, QaConfig
from lib.qa_capabilities import INAPPLICABLE, MEASURED, UNAVAILABLE, Capability
from lib.qa_observations import DETAIL_CAP, Observations, ProbeJob
from lib.qa_runners import claude_cloud, cursor_cloud, local_docker
from lib.redact import redact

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
class EnvironmentManifest:
    runner: str
    lane: str
    run_id: str
    capabilities: tuple[Capability, ...]
    optional: tuple[OptionalProbe, ...]
    untestable: tuple[UntestableClaim, ...]
    complete: bool
    diagnostics: tuple[str, ...]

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

    def receipt(self) -> dict[str, object]:
        return {
            "runner": self.runner,
            "lane": self.lane,
            "run_id": self.run_id,
            "complete": self.complete,
            "parity": self.parity,
            "capabilities": {cap.name: cap.status for cap in self.capabilities},
            "untestable": {
                item.claim: {cap.name: cap.status for cap in item.missing} for item in self.untestable
            },
            "missing_optional": {probe.name: probe.status for probe in self.missing_optional},
            "explanations": {item.claim: item.reason for item in self.untestable},
        }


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
) -> EnvironmentManifest:
    if job.runner not in QA_RUNNERS:
        raise ValueError(f"unknown QA runner {job.runner!r}; expected one of {', '.join(QA_RUNNERS)}")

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
        capabilities=tuple(by_name.values()),
        optional=optional_probes,
        untestable=tuple(untestable),
        complete=observations.complete,
        diagnostics=tuple(_clean(diag, cap=DETAIL_CAP) for diag in observations.diagnostics),
    )
