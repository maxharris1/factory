"""Whether a clean lane may investigate past its mandatory result (#5792).

Pure eligibility: it reads only the lane's `result.json`, writes nothing, runs no probe and never
extends the lane deadline.
"""

from __future__ import annotations

import json
import os
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from lib import qa_exploration
from lib.brief.qa import Scenario as LaneScenario
from lib.factory_md import QaConfig
from lib.qa_charter import Probe
from lib.qa_lane_measure import LaneBinding, LaneMeasurement, gate_exploration
from lib.qa_storage import RESULT_CAP, RESULT_NAME

_RESULT_STATUSES = frozenset({"PASS", "ISSUES", "BLOCKED"})
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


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

    def __post_init__(self) -> None:
        if type(self.lane_no) is not int or self.lane_no < 1:
            raise ValueError("lane_no must be a positive integer")
        if not isinstance(self.work_dir, Path):
            raise ValueError("work_dir must be a Path")
        if isinstance(self.lane_deadline, bool) or not isinstance(self.lane_deadline, (int, float)):
            raise ValueError("lane_deadline must be a time.monotonic() reading")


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

    probes = tuple(dict.fromkeys(probe for item in gated.charters for probe in item.probes))
    return Eligible(offer=gated, probes=probes)
