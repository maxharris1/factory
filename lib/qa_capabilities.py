from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from lib.factory_md import QA_RUNNERS, QaConfig

if TYPE_CHECKING:
    from lib.qa_smoke import Check

MEASURED = "measured"
UNAVAILABLE = "unavailable"
UNVERIFIED = "unverified"
INAPPLICABLE = "inapplicable"

APP_SERVICES = "app services"
FIXTURES = "fixture readiness"
DATASTORE = "isolated datastore"
BROWSER = "browser diagnostics"
ARTIFACTS = "artifacts"

_REMEDIES = {
    APP_SERVICES: "run qa.lane.boot and every qa.lane.doctor command on {runner} and record a passing probe",
    FIXTURES: "run qa.fixtures.load on {runner} and probe that the seeded records are readable",
    DATASTORE: (
        "probe a disposable database the lane owns on {runner}; "
        "a successful evidence write does not prove database readiness"
    ),
    BROWSER: (
        "open qa.lane.base_url in the lane's browser on {runner} and capture console and network logs; "
        "a successful evidence write does not prove browser readiness"
    ),
    ARTIFACTS: "run `orch qa smoke --repo <owner>/<repo> --runner {runner}` until its evidence write passes",
}

_SERVICE_PROFILES = frozenset({"full-stack", "supabase"})


@dataclass(frozen=True)
class Probe:
    capability: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class Capability:
    name: str
    status: str
    detail: str = ""
    remedy: str | None = None

    @property
    def verified(self) -> bool:
        return self.status == MEASURED


def describe(qa: QaConfig, *, browser: bool) -> dict[str, bool]:
    services = qa.profile in _SERVICE_PROFILES
    return {
        APP_SERVICES: services,
        FIXTURES: qa.fixtures_load is not None,
        DATASTORE: services,
        BROWSER: browser,
        ARTIFACTS: True,
    }


def from_smoke(checks: Iterable[Check]) -> tuple[Probe, ...]:
    return tuple(
        Probe(ARTIFACTS, check.ok, check.detail)
        for check in checks
        if check.name == "evidence write" and not check.detail.startswith("skipped (")
    )


def assess(qa: QaConfig, runner: str, probes: Iterable[Probe], *, browser: bool) -> tuple[Capability, ...]:
    if runner not in QA_RUNNERS:
        raise ValueError(f"unknown QA runner {runner!r}; expected one of {', '.join(QA_RUNNERS)}")
    required = describe(qa, browser=browser)
    results: dict[str, Probe] = {}
    for probe in probes:
        if probe.capability not in required:
            raise ValueError(f"unknown QA capability {probe.capability!r}")
        if probe.capability not in results or results[probe.capability].ok:
            results[probe.capability] = probe
    report = []
    for name, needed in required.items():
        probe = results.get(name)
        if not needed:
            report.append(Capability(name, INAPPLICABLE))
        elif probe is not None and probe.ok:
            report.append(Capability(name, MEASURED, probe.detail))
        else:
            remedy = _REMEDIES[name].format(runner=runner)
            if probe is None:
                report.append(Capability(name, UNVERIFIED, "no probe has run", remedy))
            else:
                report.append(Capability(name, UNAVAILABLE, probe.detail, remedy))
    return tuple(report)
