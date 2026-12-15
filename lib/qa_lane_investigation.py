"""Whether a clean lane may investigate past its mandatory result (#5792, #5789).

Pure eligibility: it reads only `result.json`, the fixture lane marker and read-only baseline
snapshot tables, writes nothing, runs no probe and never extends the lane deadline.
"""

from __future__ import annotations

import json
import os
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from lib import qa_capabilities as caps
from lib import qa_charter, qa_exploration, qa_fixture_db
from lib.brief.qa import Scenario as LaneScenario
from lib.factory_md import QaConfig
from lib.qa_charter import Probe
from lib.qa_lane_measure import LaneBinding, LaneMeasurement, LaneTarget, gate_exploration, loopback_origin
from lib.qa_storage import RESULT_CAP, RESULT_NAME

_RESULT_STATUSES = frozenset({"PASS", "ISSUES", "BLOCKED"})
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_WRITE_PROBES = frozenset(probe.id for probe in qa_charter.CATALOG if probe.writes)


@dataclass(frozen=True)
class InvestigationRequest:
    lane_no: int
    kind: str
    binding: LaneBinding
    measurement: LaneMeasurement
    qa: QaConfig
    exploration: qa_exploration.Config | None
    scenarios: tuple[LaneScenario, ...]
    work_dir: Path
    lane_deadline: float
    target: LaneTarget
    url: str
    requested: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.lane_no) is not int or self.lane_no < 1:
            raise ValueError("lane_no must be a positive integer")
        if not isinstance(self.work_dir, Path):
            raise ValueError("work_dir must be a Path")
        if isinstance(self.lane_deadline, bool) or not isinstance(self.lane_deadline, (int, float)):
            raise ValueError("lane_deadline must be a time.monotonic() reading")
        if not isinstance(self.target, LaneTarget):
            raise ValueError("target must be a LaneTarget")
        if type(self.url) is not str:
            raise ValueError("url must be a string")
        if not isinstance(self.requested, tuple) or not all(type(item) is str for item in self.requested):
            raise ValueError("requested must be a tuple of strings")


@dataclass(frozen=True)
class Declined:
    reason: str


@dataclass(frozen=True)
class Eligible:
    offer: qa_exploration.Offer
    probes: tuple[Probe, ...]


def _read_result(path: Path) -> object | Declined:
    try:
        fd = os.open(path, _READ_FLAGS)
    except OSError:
        return Declined("no mandatory result")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return Declined("no mandatory result")
        if info.st_size > RESULT_CAP:
            return Declined("malformed mandatory result")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(RESULT_CAP + 1)
    finally:
        os.close(fd)
    if len(raw) > RESULT_CAP:
        return Declined("malformed mandatory result")
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return Declined("malformed mandatory result")


def _check_result(request: InvestigationRequest) -> Declined | None:
    data = _read_result(request.work_dir / RESULT_NAME)
    if isinstance(data, Declined):
        return data
    if not isinstance(data, Mapping):
        return Declined("malformed mandatory result")
    status, scenarios = data.get("status"), data.get("scenarios")
    if (
        type(status) is not str
        or status not in _RESULT_STATUSES
        or not isinstance(scenarios, list)
        or not scenarios
        or not all(isinstance(item, Mapping) for item in scenarios)
    ):
        return Declined("malformed mandatory result")
    lane = data.get("lane")
    if data.get("run_id") != request.binding.run_id or type(lane) is not int or lane != request.lane_no:
        return Declined("mandatory result is for another run or lane")
    if data.get("commit") != request.binding.revision:
        return Declined("mandatory result is for another head")
    return None


def _remaining(deadline: float, clock: Callable[[], float]) -> float | None:
    now = clock()
    if isinstance(now, bool) or not isinstance(now, (int, float)):
        return None
    return deadline - now


def _check_isolated_reset(
    binding: LaneBinding, target: LaneTarget, measurement: LaneMeasurement
) -> Declined | None:
    handle = target.handle
    if handle is None:
        return Declined("no fixture handle")
    if target.baseline is None:
        return Declined("no claim-time baseline")
    if (handle.lane, handle.run_id) != (binding.lane, binding.run_id) or (
        os.path.realpath(handle.root) != os.path.realpath(binding.owner.root)
    ):
        return Declined("fixture handle belongs to another lane or run")
    manifest = measurement.manifest
    if manifest is None or manifest.scratch is None or (
        os.path.realpath(handle.db) not in {os.path.realpath(path) for path in manifest.scratch.paths}
    ):
        return Declined("fixture handle does not match the measured database")
    measured_baseline = measurement.measured_baseline
    if measured_baseline is None:
        return Declined("no measured baseline")
    if qa_fixture_db.compare(measured_baseline, target.baseline):
        return Declined("claim-time baseline does not match the measured baseline")
    observations = measurement.observations
    expected_tables = {
        name: {"before_rows": stat.rows, "after_rows": stat.rows, "changed": False}
        for name, stat in measured_baseline.items()
    }
    if (
        observations is None
        or not observations.data
        or any(
            record.get("lane") != binding.lane
            or record.get("run_id") != binding.run_id
            or record.get("tables") != expected_tables
            for record in observations.data
        )
    ):
        return Declined("claim-time baseline does not match the measured baseline")
    try:
        snapshot_stats = qa_fixture_db.snapshot_aggregate(handle, env=target.env)
    except Exception as exc:
        return Declined(f"fixture isolation refused ({type(exc).__name__})")
    if snapshot_stats is None:
        return Declined("no fixture baseline snapshot")
    if qa_fixture_db.compare(measured_baseline, snapshot_stats):
        return Declined("fixture baseline snapshot does not match claim-time baseline")
    return None


def _check_target_origin(url: str, target: LaneTarget, measurement: LaneMeasurement) -> Declined | None:
    app_measured = any(
        item.capability == caps.APP_SERVICES and item.status == caps.MEASURED for item in measurement.measured
    )
    measured = (
        None
        if not app_measured or measurement.measured_origin is None
        else loopback_origin(measurement.measured_origin)
    )
    if measured is None or target.base_url is None:
        return Declined("no measured lane origin")
    target_origin = loopback_origin(target.base_url)
    if target_origin is None:
        return Declined("target is not loopback http")
    requested = loopback_origin(url)
    if requested is None:
        return Declined("target is not loopback http")
    if target_origin != measured or requested != measured:
        return Declined("target is not the measured lane origin")
    return None


def _select_probes(offer: qa_exploration.Offer, requested: tuple[str, ...]) -> tuple[Probe, ...] | Declined:
    offered = tuple(dict.fromkeys(probe for item in offer.charters for probe in item.probes if not probe.writes))
    offered_ids = {probe.id for probe in offered}
    for probe_id in requested:
        if probe_id in _WRITE_PROBES:
            return Declined(f"write probe refused: {probe_id}")
        if probe_id not in offered_ids:
            return Declined(f"probe outside the charter: {probe_id}")
    if not offered:
        return Declined("no runnable probe")
    if not requested:
        return offered
    wanted = set(requested)
    return tuple(probe for probe in offered if probe.id in wanted)


def check_eligibility(
    request: InvestigationRequest, *, clock: Callable[[], float] = time.monotonic
) -> Eligible | Declined:
    found = request.exploration
    if found is None:
        return Declined("not requested")
    if found.action != "read":
        return Declined("write exploration refused: the lane is read-only")

    refused = _check_result(request)
    if refused is not None:
        return refused

    gated = gate_exploration(
        request.measurement, request.binding, found, request.scenarios, request.qa, kind=request.kind
    )
    if isinstance(gated, qa_exploration.Unavailable):
        return Declined(gated.reason)

    remaining = _remaining(request.lane_deadline, clock)
    if remaining is None or not qa_exploration.has_handover_reserve(remaining, gated.minutes):
        return Declined("too little lane time for the budget and Hand-over")

    refused = _check_isolated_reset(request.binding, request.target, request.measurement)
    if refused is not None:
        return refused

    refused = _check_target_origin(request.url, request.target, request.measurement)
    if refused is not None:
        return refused

    probes = _select_probes(gated, request.requested)
    if isinstance(probes, Declined):
        return probes
    return Eligible(offer=gated, probes=probes)
