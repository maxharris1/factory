from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from lib import qa_capabilities as caps
from lib import qa_fixture_db
from lib.factory_md import QA_RUNNERS
from lib.qa_capabilities import INAPPLICABLE, MEASURED, UNAVAILABLE
from lib.qa_env_manifest import MANIFEST_ORIGINS, ManifestOrigin, valid_scratch_path
from lib.qa_fixture_db import LaneHandle
from lib.qa_observations import DETAIL_CAP
from lib.qa_storage import check_id
from lib.redact import redact

_REVISION = re.compile(r"[0-9a-f]{40}")
_CAPABILITIES = frozenset({caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS})
_STATUSES = frozenset({MEASURED, UNAVAILABLE, INAPPLICABLE})
_BOUND_FIELDS = ("revision", "run_id", "lane", "attempt", "runner", "owner")
# Linux proc(5): fields after the last ')' start at field 3 (state), so field 22 (starttime) is index 19.
_STARTTIME_AFTER_COMM = 19
_DEAD_PROC_STATES = frozenset({b"Z", b"X", b"x"})


def _check_int(value: object, what: str, *, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError(f"{what} must be an integer >= {minimum}")
    return value


def _clean_reason(text: object) -> str:
    if type(text) is not str:
        raise ValueError("reason must be a string")
    return " ".join(redact(text).split())[:DETAIL_CAP]


def _parse_proc_stat_started(raw: bytes) -> int:
    end = raw.rfind(b")")
    if end == -1:
        raise ValueError("malformed /proc stat: missing comm terminator")
    fields = raw[end + 1 :].split()
    if len(fields) <= _STARTTIME_AFTER_COMM:
        raise ValueError("malformed /proc stat: missing starttime field")
    if fields[0] in _DEAD_PROC_STATES:
        state = fields[0].decode("ascii")
        raise ProcessLookupError(f"process is not live (state {state})")
    return int(fields[_STARTTIME_AFTER_COMM])


@dataclass(frozen=True)
class ScratchOwner:
    pid: int
    started: int
    root: str

    def __post_init__(self) -> None:
        _check_int(self.pid, "pid", minimum=1)
        _check_int(self.started, "started", minimum=0)
        if type(self.root) is not str or "\x00" in self.root:
            raise ValueError("owner root must be an absolute path without null bytes")
        path = Path(self.root)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("owner root must be an absolute path without '..'")

    @classmethod
    def read(
        cls,
        pid: int,
        handle: LaneHandle,
        *,
        env: Mapping[str, str] | None = None,
    ) -> ScratchOwner:
        _check_int(pid, "pid", minimum=1)
        if not isinstance(handle, LaneHandle):
            raise ValueError("handle must be a LaneHandle")
        qa_fixture_db.check(handle, env=env)
        started = _parse_proc_stat_started(Path(f"/proc/{pid}/stat").read_bytes())
        return cls(pid=pid, started=started, root=str(handle.root))


@dataclass(frozen=True)
class LaneBinding:
    revision: str
    run_id: str
    lane: str
    attempt: int
    runner: str
    owner: ScratchOwner
    origin: ManifestOrigin

    def __post_init__(self) -> None:
        if type(self.revision) is not str or _REVISION.fullmatch(self.revision) is None:
            raise ValueError("revision must be 40 lowercase hex characters")
        check_id(self.run_id, "run_id")
        check_id(self.lane, "lane")
        _check_int(self.attempt, "attempt", minimum=1)
        if type(self.runner) is not str or self.runner not in QA_RUNNERS:
            raise ValueError(f"unknown QA runner {self.runner!r}; expected one of {', '.join(QA_RUNNERS)}")
        if not isinstance(self.owner, ScratchOwner):
            raise ValueError("owner must be a ScratchOwner")
        if type(self.origin) is not str or self.origin not in MANIFEST_ORIGINS:
            raise ValueError(f"unknown manifest origin {self.origin!r}; expected one of {', '.join(MANIFEST_ORIGINS)}")
        if not valid_scratch_path(self.owner.root, self.lane):
            raise ValueError("owner root must be an absolute scratch path scoped to the lane")


@dataclass(frozen=True)
class Measured:
    capability: str
    status: str
    reason: str
    binding: LaneBinding

    def __post_init__(self) -> None:
        if type(self.capability) is not str or self.capability not in _CAPABILITIES:
            raise ValueError(f"unknown QA capability {self.capability!r}")
        if type(self.status) is not str or self.status not in _STATUSES:
            raise ValueError(f"invalid measured status {self.status!r}")
        if not isinstance(self.binding, LaneBinding):
            raise ValueError("binding must be a LaneBinding")
        object.__setattr__(self, "reason", _clean_reason(self.reason))


@dataclass(frozen=True)
class LaneMeasurement:
    binding: LaneBinding
    measured: tuple[Measured, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.binding, LaneBinding):
            raise ValueError("binding must be a LaneBinding")
        if not isinstance(self.measured, tuple):
            raise ValueError("measured must be a tuple of Measured")
        seen: set[str] = set()
        for item in self.measured:
            if not isinstance(item, Measured):
                raise ValueError("measured entries must be Measured")
            if item.binding != self.binding:
                raise ValueError(f"measured {item.capability!r} binding does not match lane binding")
            if item.capability in seen:
                raise ValueError(f"duplicate measured capability {item.capability!r}")
            seen.add(item.capability)

    def receipt(self) -> dict[str, object]:
        return {
            "binding": {
                "revision": self.binding.revision,
                "run_id": self.binding.run_id,
                "lane": self.binding.lane,
                "attempt": self.binding.attempt,
                "runner": self.binding.runner,
                "origin": self.binding.origin,
                "owner": {
                    "pid": self.binding.owner.pid,
                    "started": self.binding.owner.started,
                    "root": self.binding.owner.root,
                },
            },
            "capabilities": {
                item.capability: {"status": item.status, "reason": item.reason}
                for item in self.measured
            },
        }


@dataclass(frozen=True)
class Stale:
    fields: tuple[str, ...]
    reason: str

    def __post_init__(self) -> None:
        if not isinstance(self.fields, tuple) or not self.fields or not all(type(f) is str and f for f in self.fields):
            raise ValueError("fields must be a non-empty tuple of field names")
        cleaned = _clean_reason(self.reason)
        if not cleaned:
            raise ValueError("reason must be non-empty")
        object.__setattr__(self, "reason", cleaned)


def accept(measurement: LaneMeasurement, expected: LaneBinding) -> LaneMeasurement | Stale:
    if not isinstance(measurement, LaneMeasurement):
        raise ValueError("measurement must be a LaneMeasurement")
    if not isinstance(expected, LaneBinding):
        raise ValueError("expected must be a LaneBinding")
    actual = measurement.binding
    if actual.origin != "dispatched" or expected.origin != "dispatched":
        return Stale(("origin",), "rehearsal receipt is not dispatched proof")
    changed = tuple(name for name in _BOUND_FIELDS if getattr(actual, name) != getattr(expected, name))
    if changed:
        return Stale(changed, "fresh observations required")
    return measurement
