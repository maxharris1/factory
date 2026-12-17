"""Read-only investigation after a lane's mandatory result (#5792, #5789, #5785)."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import secrets
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Generic, Protocol, TypeVar

from lib import qa_capabilities as caps
from lib import qa_charter, qa_exploration, qa_fixture_db
from lib.brief.qa import Scenario as LaneScenario
from lib.factory_md import QaConfig
from lib.qa_charter import Capture, Probe
from lib.qa_exploration import Observation
from lib.qa_fixture_db import LaneHandle
from lib.qa_lane_measure import (
    DeadlineExceeded, LaneBinding, LaneMeasurement, LaneTarget, gate_exploration, loopback_origin,
)
from lib.qa_storage import RESULT_CAP, RESULT_NAME

_RESULT_STATUSES = frozenset({"PASS", "ISSUES", "BLOCKED"})
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_HASH_CHUNK = 65536
_HEX_LOWER = frozenset("0123456789abcdef")
_WRITE_PROBES = frozenset(probe.id for probe in qa_charter.CATALOG if probe.writes)
_SELECTION = "selection-rapid-switch"
POST_BOOT_PROBES: tuple[str, ...] = (_SELECTION,)
_MEASUREMENT_RECORD = "exploration/measurement.json"
_RESET_RESERVE_SECONDS = 10.0
ProbeRunner = Callable[[Probe, Path, float], Observation]
T = TypeVar("T")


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
    command_deadline: float | None = None

    def __post_init__(self) -> None:
        if type(self.lane_no) is not int or self.lane_no < 1:
            raise ValueError("lane_no must be a positive integer")
        if not isinstance(self.work_dir, Path):
            raise ValueError("work_dir must be a Path")
        if isinstance(self.lane_deadline, bool) or not isinstance(self.lane_deadline, (int, float)):
            raise ValueError("lane_deadline must be a time.monotonic() reading")
        if self.command_deadline is not None and (
            isinstance(self.command_deadline, bool) or not isinstance(self.command_deadline, (int, float))
        ):
            raise ValueError("command_deadline must be a time.monotonic() reading or None")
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
class ArtifactIntegrity:
    intact: bool
    mismatches: tuple[str, ...] = ()


@dataclass(frozen=True)
class Eligible:
    offer: qa_exploration.Offer
    probes: tuple[Probe, ...]
    required: tuple[tuple[str, int, str], ...] = ()


class RestoreFn(Protocol):
    def __call__(self, handle: LaneHandle, *, env: Mapping[str, str] | None = None) -> None: ...


class ReadbackCheck(Protocol):
    def __call__(self, handle: LaneHandle, *, env: Mapping[str, str] | None = None) -> bool: ...


@dataclass(frozen=True)
class ResetReport:
    attempted: bool
    command: str
    exit_code: int
    verified: bool
    detail: str
    evidence: Mapping[str, object] | None = None


@dataclass(frozen=True)
class Investigated:
    exploration: qa_exploration.Exploration | qa_exploration.Refused
    actions: int
    reset: ResetReport
    cleanup_ran: bool = True
    cleanup_error: str | None = None
    artifacts: ArtifactIntegrity | None = None


@dataclass(frozen=True)
class HandoverOutcome(Generic[T]):
    investigation: Investigated | Declined | None
    handover_result: T
    investigation_error: str | None = None

    @property
    def artifacts(self) -> ArtifactIntegrity | None:
        return self.investigation.artifacts if isinstance(self.investigation, Investigated) else None


def _open_error(exc: OSError, target: str | Path, *, dir_fd: int | None = None) -> str:
    if exc.errno == errno.ENOENT:
        return "missing"
    if exc.errno == errno.ELOOP:
        return "symlinked"
    if exc.errno == errno.ENOTDIR:
        try:
            info = os.lstat(target, dir_fd=dir_fd) if dir_fd is not None else os.lstat(target)
        except OSError:
            pass
        else:
            if stat.S_ISLNK(info.st_mode):
                return "symlinked"
    return "not a file"


def _hash_required(work_dir: Path, rel: str) -> tuple[int, str] | str:
    parts = rel.split("/")
    try:
        dir_fd = os.open(work_dir, _DIR_FLAGS)
    except OSError as exc:
        return _open_error(exc, work_dir)
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(part, _DIR_FLAGS, dir_fd=dir_fd)
            except OSError as exc:
                return _open_error(exc, part, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        try:
            fd = os.open(parts[-1], _READ_FLAGS, dir_fd=dir_fd)
        except OSError as exc:
            return _open_error(exc, parts[-1], dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return "not a file"
        if info.st_nlink == 0:
            return "missing"
        if info.st_nlink != 1:
            return "hardlinked"
        digest = hashlib.sha256()
        size = 0
        while chunk := os.read(fd, _HASH_CHUNK):
            size += len(chunk)
            digest.update(chunk)
        return size, digest.hexdigest()
    except OSError:
        return "not a file"
    finally:
        os.close(fd)


def _valid_required_path(path: object) -> bool:
    if type(path) is not str or not path or "\x00" in path or "\\" in path or path.startswith("/"):
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    return parts[0] not in ("exploration", RESULT_NAME)


def _collect_required(data: Mapping[str, object]) -> tuple[tuple[str, int, str], ...] | Declined:
    groups: list[object] = []
    if "artifacts" in data:
        groups.append(data["artifacts"])
    scenarios = data.get("scenarios")
    assert isinstance(scenarios, list)
    for scenario in scenarios:
        if isinstance(scenario, Mapping) and "artifacts" in scenario:
            groups.append(scenario["artifacts"])
    seen: dict[str, tuple[int, str]] = {}
    for group in groups:
        if not isinstance(group, list):
            return Declined("malformed required artifacts")
        for entry in group:
            if not isinstance(entry, Mapping):
                return Declined("malformed required artifacts")
            path = entry.get("path")
            if not _valid_required_path(path):
                return Declined("invalid required artifact path")
            assert type(path) is str
            size = entry.get("size")
            sha256 = entry.get("sha256")
            if (
                type(size) is not int
                or size < 0
                or type(sha256) is not str
                or len(sha256) != 64
                or not all(ch in _HEX_LOWER for ch in sha256)
            ):
                return Declined("malformed required artifacts")
            spec = (size, sha256)
            if path in seen:
                if seen[path] != spec:
                    return Declined("conflicting required artifact")
                continue
            seen[path] = spec
    return tuple((path, size, sha256) for path, (size, sha256) in seen.items())


def _snapshot_required(
    work_dir: Path, declared: tuple[tuple[str, int, str], ...]
) -> Declined | None:
    for rel, expected_size, expected_sha in declared:
        actual = _hash_required(work_dir, rel)
        if isinstance(actual, str):
            return Declined(f"required artifact {rel}: {actual}")
        if actual != (expected_size, expected_sha):
            return Declined(f"required artifact {rel}: mismatch")
    return None


def _verify_required(work_dir: Path, required: tuple[tuple[str, int, str], ...]) -> ArtifactIntegrity:
    mismatches: list[str] = []
    for rel, expected_size, expected_sha in required:
        actual = _hash_required(work_dir, rel)
        if isinstance(actual, str):
            mismatches.append(f"{rel}: {actual}")
        elif actual != (expected_size, expected_sha):
            mismatches.append(f"{rel}: modified")
    return ArtifactIntegrity(intact=not mismatches, mismatches=tuple(mismatches))


def _read_result(work_dir: Path) -> tuple[object, bytes] | Declined:
    try:
        dir_fd = os.open(work_dir, _DIR_FLAGS)
    except OSError:
        return Declined("no mandatory result")
    try:
        fd = os.open(RESULT_NAME, _READ_FLAGS, dir_fd=dir_fd)
    except OSError:
        return Declined("no mandatory result")
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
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
        return json.loads(raw.decode("utf-8")), raw
    except (ValueError, RecursionError):
        return Declined("malformed mandatory result")


def _check_result(request: InvestigationRequest) -> tuple[tuple[str, int, str], ...] | Declined:
    loaded = _read_result(request.work_dir)
    if isinstance(loaded, Declined):
        return loaded
    data, raw = loaded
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
    declared = _collect_required(data)
    if isinstance(declared, Declined):
        return declared
    return ((RESULT_NAME, len(raw), hashlib.sha256(raw).hexdigest()), *declared)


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
    except DeadlineExceeded:
        raise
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

    required = _check_result(request)
    if isinstance(required, Declined):
        return required

    gated = gate_exploration(
        request.measurement, request.binding, found, request.scenarios, request.qa, kind=request.kind
    )
    if isinstance(gated, qa_exploration.Unavailable):
        return Declined(gated.reason)

    remaining = _remaining(request.lane_deadline, clock)
    if remaining is None or not qa_exploration.has_handover_reserve(remaining, gated.minutes):
        return Declined("too little lane time for the budget and Hand-over")
    if request.command_deadline is not None:
        reset_reserve = min(_RESET_RESERVE_SECONDS, gated.minutes * 60 / 4)
        left = _remaining(request.command_deadline, clock)
        if left is None or left <= reset_reserve:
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
    refused = _snapshot_required(request.work_dir, required[1:])
    if refused is not None:
        return refused
    return Eligible(offer=gated, probes=probes, required=required)


def _write_json(path: Path, data: object) -> None:
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        tmp = f".{path.name}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream)
            os.replace(tmp, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        except Exception:
            os.unlink(tmp, dir_fd=directory)
            raise
    finally:
        os.close(directory)


class SelectionSession(Protocol):
    def select(self, row: str) -> None:
        """Request a row without waiting for its details to load."""
        ...

    def wait_settled(self, deadline: float) -> None: ...
    def refresh(self) -> None: ...
    def snapshot(self) -> tuple[str, str]:
        """Return the selected row and the identity shown in its detail panel."""
        ...


def selection_observation(
    captures: tuple[Capture, Capture],
    *,
    artifact: str = f"exploration/{_SELECTION}.json",
) -> Observation:
    settled, refreshed = captures
    contrary = "\n".join(
        f"previous={c.previous} requested={c.requested} selected={c.selected} shown={c.shown}"
        for c in qa_charter.contradictions(captures)
    )
    return Observation(
        probe=_SELECTION,
        steps=(f"Select {settled.previous}", f"Immediately select {settled.requested}", "Wait for details", "Refresh"),
        observed=(
            f"settled selected={settled.selected} shown={settled.shown}\n"
            f"refreshed selected={refreshed.selected} shown={refreshed.shown}"
        ),
        counterevidence=contrary or None,
        artifacts=(artifact,),
    )


def evaluate_selection_captures(captures: tuple[Capture, ...], exploration_dir: Path) -> Observation:
    settled, refreshed = captures
    artifact = f"{_SELECTION}.json"
    _write_json(exploration_dir / artifact, [asdict(c) for c in captures])
    return selection_observation((settled, refreshed), artifact=f"exploration/{artifact}")


def drive_selection_rapid_switch(
    session: SelectionSession, first: str, second: str, *, exploration_dir: Path, deadline: float
) -> Observation:
    session.select(first)
    session.select(second)
    session.wait_settled(deadline)
    settled = Capture(first, second, *session.snapshot())
    session.refresh()
    refreshed = Capture(first, second, *session.snapshot())
    return evaluate_selection_captures((settled, refreshed), exploration_dir)


def _valid_artifact(work_dir: Path, name: str) -> bool:
    if (
        not name.startswith("exploration/")
        or "\\" in name
        or "\x00" in name
        or name in (qa_exploration.RECORD, _MEASUREMENT_RECORD)
    ):
        return False
    path = work_dir
    for part in name.split("/"):
        if part in ("", ".", ".."):
            return False
        path = path / part
        if path.is_symlink():
            return False
    try:
        info = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 0


def _reset_and_verify(
    request: InvestigationRequest,
    command: str,
    restore: RestoreFn,
    readback_check: ReadbackCheck | None,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> ResetReport:
    handle, env = request.target.handle, request.target.env
    baseline = request.measurement.measured_baseline
    assert handle is not None and baseline is not None
    if deadline is not None and clock() >= deadline:
        return ResetReport(True, command, 1, False, "fixture reset skipped (handover reserve)")
    try:
        restore(handle, env=env)
    except DeadlineExceeded:
        return ResetReport(True, command, 1, False, "fixture reset timed out")
    except Exception as exc:
        return ResetReport(True, command, 1, False, f"fixture reset failed ({type(exc).__name__})")

    if deadline is not None and clock() >= deadline:
        return ResetReport(True, command, 0, False, "reset readback skipped (handover reserve)")
    try:
        after = qa_fixture_db.aggregate(handle, env=env)
        evidence = qa_fixture_db.evidence(handle, baseline, after)
        qa_fixture_db.check_record(evidence)
        changed = qa_fixture_db.compare(baseline, after)
    except DeadlineExceeded:
        return ResetReport(True, command, 0, False, "reset readback timed out")
    except Exception as exc:
        return ResetReport(True, command, 0, False, f"reset readback failed ({type(exc).__name__})")

    if changed:
        detail = f"reset left {len(changed)} table{'s' if len(changed) != 1 else ''} changed"
        return ResetReport(True, command, 0, False, detail, evidence)
    if readback_check is not None:
        if deadline is not None and clock() >= deadline:
            return ResetReport(True, command, 0, False, "readback check skipped (handover reserve)", evidence)
        try:
            ok = readback_check(handle, env=env)
        except DeadlineExceeded:
            return ResetReport(True, command, 0, False, "readback check timed out", evidence)
        except Exception as exc:
            return ResetReport(True, command, 0, False, f"readback check failed ({type(exc).__name__})", evidence)
        if ok is not True:
            return ResetReport(True, command, 0, False, "readback check did not confirm reset", evidence)

    detail = f"reset restored {len(after)} table{'s' if len(after) != 1 else ''} to claim baseline"
    return ResetReport(True, command, 0, True, detail, evidence)


def investigate(
    request: InvestigationRequest,
    runners: Mapping[str, ProbeRunner],
    *,
    clock: Callable[[], float] = time.monotonic,
    cleanup: Callable[[], None] | None = None,
    restore: RestoreFn | None = qa_fixture_db.restore,
    readback_check: ReadbackCheck | None = None,
) -> Investigated | Declined:
    """Each runner spends one attempt and must bound its I/O by the supplied monotonic deadline."""
    eligible = check_eligibility(request, clock=clock)
    if isinstance(eligible, Declined):
        return eligible
    if not callable(restore):
        return Declined("no fixture reset runner")

    record = request.work_dir / qa_exploration.RECORD
    try:
        record.parent.mkdir(exist_ok=True)
    except OSError:
        return Declined("cannot create exploration directory")
    if record.parent.is_symlink():
        return Declined("symlinked exploration directory")

    offer = eligible.offer
    start = end = clock()
    started_at = datetime.now(UTC)
    reserve_deadline = request.lane_deadline - qa_exploration.HANDOVER_MARGIN_MINUTES * 60
    if request.command_deadline is not None:
        reset_reserve = min(_RESET_RESERVE_SECONDS, offer.minutes * 60 / 4)
        deadline = min(start + offer.minutes * 60, min(reserve_deadline, request.command_deadline) - reset_reserve)
        reset_deadline: float | None = reserve_deadline
    else:
        deadline = min(start + offer.minutes * 60, reserve_deadline)
        reset_deadline = None
    actions = 0
    observations = []
    stopped = "charter-done"
    cleanup_error = None
    hard_timeout = False
    try:
        for probe in eligible.probes:
            run = runners.get(probe.id)
            if run is None:
                continue
            if actions >= offer.actions:
                stopped = "action-budget"
                break
            if clock() >= deadline:
                stopped = "time-budget"
                break
            actions += 1
            try:
                outcome = run(probe, record.parent, deadline)
                if outcome.probe != probe.id or not all(
                    _valid_artifact(request.work_dir, path) for path in outcome.artifacts
                ):
                    stopped = "probe-error"
                    break
                observations.append(asdict(outcome))
            except DeadlineExceeded:
                stopped = "time-budget"
                hard_timeout = True
                break
            except TimeoutError:
                stopped = "time-budget"
                break
            except Exception:
                stopped = "probe-error"
                break
            finally:
                end = clock()
            if end >= deadline:
                stopped = "time-budget"
                break
    finally:
        try:
            if cleanup is not None and not hard_timeout and (reset_deadline is None or clock() < reset_deadline):
                cleanup()
        except DeadlineExceeded:
            hard_timeout = True
            cleanup_error = "DeadlineExceeded"
        except Exception as exc:
            cleanup_error = type(exc).__name__
        finally:
            if hard_timeout:
                reset = ResetReport(True, offer.reset, 1, False, "fixture reset skipped (handover reserve)")
            else:
                reset = _reset_and_verify(
                    request, offer.reset, restore, readback_check, deadline=reset_deadline, clock=clock,
                )

    ended_at = started_at + timedelta(seconds=end - start)
    binding = request.binding
    data = {
        "run_id": binding.run_id,
        "lane": request.lane_no,
        "commit": binding.revision,
        "started_at": started_at.isoformat(),
        "ended_at": ended_at.isoformat(),
        "stopped": stopped,
        "observations": observations,
        "reset": {"command": reset.command, "exit_code": reset.exit_code, "verified": reset.verified},
    }
    parsed: qa_exploration.Exploration | qa_exploration.Refused
    try:
        _write_json(record, data)
    except OSError:
        parsed = qa_exploration.Refused("cannot write exploration record")
    else:
        loaded = qa_exploration._load_record(request.work_dir)
        if isinstance(loaded, qa_exploration.Refused):
            parsed = loaded
        else:
            root = request.work_dir.resolve()
            parsed = qa_exploration.parse_record(
                loaded,
                run_id=binding.run_id,
                lane=request.lane_no,
                commit=binding.revision,
                allowed=frozenset(probe.id for probe in eligible.probes),
                actions=offer.actions,
                minutes=offer.minutes,
                expected_reset=offer.reset,
                resolve_artifact=lambda item: qa_exploration._artifact(request.work_dir, root, item),
            )
    artifacts = _verify_required(request.work_dir, eligible.required)
    return Investigated(parsed, actions, reset, cleanup_error=cleanup_error, artifacts=artifacts)


def investigate_and_handover(
    request: InvestigationRequest,
    runners: Mapping[str, ProbeRunner],
    handover: Callable[[], T],
    *,
    clock: Callable[[], float] = time.monotonic,
    cleanup: Callable[[], None] | None = None,
    restore: RestoreFn | None = qa_fixture_db.restore,
    readback_check: ReadbackCheck | None = None,
) -> HandoverOutcome[T]:
    investigation: Investigated | Declined | None = None
    investigation_error: str | None = None
    try:
        investigation = investigate(
            request,
            runners,
            clock=clock,
            cleanup=cleanup,
            restore=restore,
            readback_check=readback_check,
        )
    except Exception as exc:
        investigation_error = type(exc).__name__
    return HandoverOutcome(
        investigation=investigation,
        handover_result=handover(),
        investigation_error=investigation_error,
    )
