"""Freeze a stage-series study: owner-only files and a slug-free manifest fixed at init."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, NamedTuple, get_args

from lib.brief.qa import LaneKind
from lib.dispatch.schema import QA_LANE_STATES
from lib.qa_lane_diagnosis import load_observations, load_observations_from_db
from lib.qa_lane_progress import (
    BRIEF_REFUSED,
    Attempt,
    LaneProgress,
    ObservationRecord,
    ProgressRecorder,
    ReadTally,
    _parse_observation,
    _parse_payload,
    _serialize,
    _serialize_observation,
)
from lib.qa_stage_budget import BudgetPolicy, stratum_of
from lib.qa_stage_clock import Observation, StageKey, _holes, replay, stage_clock
from lib.qa_stage_replay import _CENSORED, HeldOutcome, OutcomeKind, ReplaySpec, _observation
from lib.qa_stage_watch import WatchInput, _attempt, _attempts, _bind, _stamp

MAX_SLOTS = 50_000
MAX_CONFLICTS_PER_SLOT = 8
MAX_ATTEMPTS_PER_TICK = 2_000
MAX_FILE_BYTES = 8 * 1024 * 1024
_LIB = Path(__file__).resolve().parent
_COMPARISON_MODULES = (
    "qa_stage_series", "qa_stage_replay", "qa_stage_watch", "qa_stage_clock", "qa_stage_budget",
    "qa_lane_progress", "qa_lane_diagnosis",
)


class StudyError(ValueError):
    """Carries only a fixed token, never a path, slug or underlying error text."""


class SettingsMismatch(StudyError):
    """The study is intact but was frozen with other settings; the token names the first differing field."""


_FIELDS = ("scope", "code", "policy", "resolution_seconds", "window", "cadence_seconds")


def _real(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


@dataclass(frozen=True)
class StudySettings:
    projects: tuple[str, ...]
    policy: BudgetPolicy
    resolution_seconds: int
    window_start: float
    window_stop: float
    cadence_seconds: float
    stale_after: float
    fixed_seconds: float = 420.0

    def __post_init__(self) -> None:
        resolution = self.resolution_seconds
        if isinstance(resolution, bool) or not isinstance(resolution, int) or resolution <= 0:
            raise StudyError("resolution")
        start, stop, cadence = self.window_start, self.window_stop, self.cadence_seconds
        if not all(_real(v) for v in (start, stop, cadence)) or stop <= start or cadence <= 0:
            raise StudyError("window")
        if any(math.fmod(v, resolution) != 0 for v in (start, stop, cadence)):
            raise StudyError("off-grid")
        if (stop - start) // cadence + 1 > MAX_SLOTS:
            raise StudyError("too-many-slots")
        projects = self.projects
        if (
            not isinstance(projects, tuple) or not projects
            or not all(isinstance(p, str) and p.strip() for p in projects)
            or len({p.casefold() for p in projects}) != len(projects)
        ):
            raise StudyError("projects")
        if not isinstance(self.policy, BudgetPolicy) or any(
            p.casefold() in self.policy.name.casefold() for p in projects
        ):
            raise StudyError("policy")
        try:
            _ = self.spec
        except (TypeError, ValueError):
            raise StudyError("spec") from None

    @property
    def spec(self) -> ReplaySpec:
        return ReplaySpec(
            "", self.policy, self.window_start, self.window_stop,
            poll_seconds=self.cadence_seconds, stale_after=self.stale_after, fixed_seconds=self.fixed_seconds,
        )


@dataclass(frozen=True)
class Study:
    root: Path
    key: bytes
    settings: str


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def pseudonym(key: bytes, domain: str, *parts: str) -> str:
    return hmac.new(key, _canonical([domain, *parts]), hashlib.sha256).hexdigest()[:16]


def code_digest(lib: Path = _LIB) -> str:
    files = [[name, hashlib.sha256((lib / f"{name}.py").read_bytes()).hexdigest()] for name in _COMPARISON_MODULES]
    return hashlib.sha256(_canonical(files)).hexdigest()


def manifest_bytes(settings: StudySettings, key: bytes, code: str) -> bytes:
    return _canonical({
        "schema": 1,
        "scope": sorted(pseudonym(key, "project", p.casefold()) for p in settings.projects),
        "code": code,
        "policy": settings.policy.identity(),
        "spec": settings.spec.digest,
        "resolution_seconds": settings.resolution_seconds,
        "window": [float(settings.window_start), float(settings.window_stop)],
        "cadence_seconds": float(settings.cadence_seconds),
    })


def _private_dir(path: Path) -> None:
    os.mkdir(path, 0o700)
    os.chmod(path, 0o700)


def _write_private(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def init_study(root: Path, settings: StudySettings) -> Study:
    key = secrets.token_bytes(32)
    manifest = manifest_bytes(settings, key, code_digest())
    try:
        _private_dir(root)
    except FileExistsError:
        raise StudyError("exists") from None
    except OSError:
        raise StudyError("unwritable") from None
    try:
        _write_private(root / "key", key)
        _write_private(root / "study.json", manifest)
    except BaseException as failure:
        shutil.rmtree(root, ignore_errors=True)
        if isinstance(failure, OSError):
            raise StudyError("unwritable") from None
        raise
    return Study(root, key, hashlib.sha256(manifest).hexdigest())


def open_study(root: Path, settings: StudySettings) -> Study:
    try:
        stored = (root / "study.json").read_bytes()
    except OSError:
        raise StudyError("manifest") from None
    try:
        key = (root / "key").read_bytes()
    except OSError:
        raise StudyError("key") from None
    if len(key) != 32:
        raise StudyError("key")
    expected = manifest_bytes(settings, key, code_digest())
    if stored == expected:
        return Study(root, key, hashlib.sha256(stored).hexdigest())
    wanted = json.loads(expected)
    try:
        found = json.loads(stored)
    except ValueError:
        raise StudyError("manifest") from None
    if not isinstance(found, dict) or found.keys() != wanted.keys():
        raise StudyError("manifest")
    for field in _FIELDS:
        if found[field] != wanted[field]:
            raise SettingsMismatch(field)
    if found["spec"] != wanted["spec"]:
        raise SettingsMismatch("spec")
    raise StudyError("manifest")


_RUNNER = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


TickReason = Literal["lanes-unreadable", "progress-unreadable", "over-cap"]


@dataclass(frozen=True)
class Tick:
    slot: int
    status: Literal["ok", "missed"]
    reason: TickReason | None = None
    outcome: Literal["written", "unchanged", "conflict"] = "written"


def export_tick(
    root: Path,
    settings: StudySettings,
    *,
    at: float,
    progress: Path,
    observations: Path | None = None,
    db: Path | None = None,
) -> Tick:
    study = open_study(root, settings)
    if not _real(at):
        raise StudyError("off-grid")
    if not settings.window_start <= at <= settings.window_stop:
        raise StudyError("out-of-window")
    if math.fmod(at - settings.window_start, settings.cadence_seconds) != 0:
        raise StudyError("off-grid")
    if (observations is None) == (db is None):
        raise StudyError("source")
    slot = int((at - settings.window_start) // settings.cadence_seconds)
    tick = {"schema": 1, "settings": study.settings, "slot": slot, "at": float(at)}
    lanes = _read_lanes(settings.projects, at, observations, db)
    if lanes is None:
        return _commit(study, Tick(slot, "missed", "lanes-unreadable"), tick)
    try:
        with os.scandir(progress):
            pass
    except OSError:
        return _commit(study, Tick(slot, "missed", "progress-unreadable"), tick)
    groups = {slug: _groups(slug, project_lanes, settings.window_start) for slug, project_lanes in lanes.items()}
    if sum(map(len, groups.values())) > MAX_ATTEMPTS_PER_TICK:
        return _commit(study, Tick(slot, "missed", "over-cap"), tick)
    recorder = ProgressRecorder(progress)
    owners: dict[Attempt, set[str]] = {}
    for slug, project_groups in groups.items():
        for group in project_groups:
            if (attempt := _identify(group, slug)[0]) is not None:
                owners.setdefault(attempt, set()).add(slug)
    shared = {attempt for attempt, slugs in owners.items() if len(slugs) > 1}
    held = {**tick, "projects": {}}
    tick["projects"] = {}
    for slug, project_groups in groups.items():
        project = pseudonym(study.key, "project", slug.casefold())
        pairs = _rows(study.key, recorder, slug, project_groups, at, shared)
        tick["projects"][project] = [row for row, _ in pairs]
        held["projects"][project] = [entry for _, entry in pairs]
    return _commit(study, Tick(slot, "ok"), tick, held)


def _read_lanes(
    projects: tuple[str, ...], at: float, observations: Path | None, db: Path | None,
) -> dict[str, list[dict]] | None:
    try:
        if observations is not None:
            shared = load_observations(observations)
            return {slug: shared for slug in projects}
        until = datetime.fromtimestamp(at, timezone.utc)
        return {
            slug: load_observations_from_db(db, repo=slug, until=until, require_schema=True) for slug in projects
        }
    except (OSError, ValueError, sqlite3.Error):
        return None


def _groups(slug: str, lanes: list[dict], window_start: float) -> list[list[dict]]:
    groups: dict[object, list[dict]] = {}
    for index, lane in enumerate(lanes):
        if str(lane.get("repo", "")).lower() == slug.lower():
            groups.setdefault(_attempt(lane) or index, []).append(lane)
    return [group for group in groups.values() if not all(_ended_before(lane, window_start) for lane in group)]


def _ended_before(lane: dict, window_start: float) -> bool:
    finished = _stamp(lane.get("finished_at"))
    return finished is not None and finished < window_start and lane.get("lifecycle_unreadable") is not True


def _identify(group: list[dict], slug: str) -> tuple[Attempt | None, set[object], list]:
    hashable = [lane if isinstance(lane.get("kind"), str) else {**lane, "kind": None} for lane in group]
    return _attempts(hashable, slug)[0]


def _rows(
    key: bytes, recorder: ProgressRecorder, slug: str, groups: list[list[dict]], at: float, shared: set[Attempt],
) -> list[tuple[dict, dict]]:
    """Bind each group to its recorder files unless another project has the same identity: the path has no project."""
    rows = []
    for group in groups:
        attempt, roles, lifecycle = _identify(group, slug)
        try:
            if attempt is not None:
                recorder.path_for(attempt)
        except ValueError:
            bound = WatchInput(None, None, "incompatible-input", "lane-identity-unreadable")
        else:
            role = next(iter(roles)) if len(roles) == 1 else None
            bound = _bind(recorder, attempt, roles, lifecycle, at) if attempt not in shared else WatchInput(
                attempt, role if isinstance(role, str) else None, "incompatible-input", "lane-identity-conflict",
            )
        row = _row(key, slug, group, bound)
        held = {"attempt": row["attempt"], "lanes": sorted((_lifecycle(lane) for lane in group), key=_canonical)}
        rows.append((row, held))
    return sorted(rows, key=lambda pair: (pair[0]["attempt"] or "", _canonical(pair[0]), _canonical(pair[1])))


def _row(key: bytes, slug: str, group: list[dict], bound: WatchInput) -> dict[str, object]:
    project = slug.casefold()
    prs = {(type(lane.get("pr")), str(lane.get("pr"))) for lane in group}
    pr = next(iter(prs)) if len(prs) == 1 else None
    attempt, role = bound.attempt, bound.lane_role
    return {
        "attempt": None if attempt is None else pseudonym(
            key, "attempt", project, attempt.lane_id, attempt.run_id, str(attempt.attempt), attempt.runner,
        ),
        "recorder": None if attempt is None else pseudonym(
            key, "recorder", attempt.lane_id, attempt.run_id, str(attempt.attempt), attempt.runner,
        ),
        "pr": pseudonym(key, "pr", project, pr[1]) if pr and pr[0] in (int, str) and pr[1] else None,
        "runner": None if attempt is None else attempt.runner if _RUNNER.fullmatch(attempt.runner) else "other",
        "role": role if role is None or role in get_args(LaneKind) else "other",
        "number": None if attempt is None else attempt.attempt,
        "input_status": bound.status,
        "input_reason": bound.reason,
        "progress": None if bound.progress is None else _redact(_serialize(bound.progress)),
        "record": _redact(_serialize_observation(bound.record)) if bound.status == "bound" else None,
    }


_IDENTITY_KEYS = frozenset({"lane_id", "run_id", "attempt", "runner", "pool_member"})


def _redact(payload: dict[str, object]) -> dict[str, object]:
    return {name: value for name, value in payload.items() if name not in _IDENTITY_KEYS}


def _lifecycle(lane: dict) -> dict[str, object]:
    state, reason = lane.get("state"), lane.get("reason")
    if reason is None:
        reason_class = "none"
    elif reason == BRIEF_REFUSED:
        reason_class = "brief-refused"
    elif isinstance(reason, str) and reason.startswith("launch-failed:"):
        reason_class = "launch-failed"
    else:
        reason_class = "other"
    return {
        "state": state if state in QA_LANE_STATES else "unrecognized",
        **{name: _stamp(lane.get(name)) for name in ("started_at", "launch_called_at", "finished_at", "at")},
        "lifecycle_unreadable": lane.get("lifecycle_unreadable") is True,
        "reason_class": reason_class,
    }


def _commit(study: Study, tick: Tick, body: dict[str, object], held: dict[str, object] | None = None) -> Tick:
    body["status"] = tick.status
    if tick.reason is not None:
        body["reason"] = tick.reason
    tick_bytes = _canonical(body)
    held_bytes = None if held is None else _canonical(held)
    if max(len(tick_bytes), len(held_bytes or b"")) > MAX_FILE_BYTES:
        header = {field: body[field] for field in ("schema", "settings", "slot", "at")}
        return _commit(study, replace(tick, status="missed", reason="over-cap"), header)
    name = f"{tick.slot}.json"
    try:
        try:
            committed = (study.root / "ticks" / name).read_bytes()
        except FileNotFoundError:
            if held_bytes is None:
                (study.root / "held" / name).unlink(missing_ok=True)
            else:
                _write_slot(study.root / "held", name, held_bytes)
            _write_slot(study.root / "ticks", name, tick_bytes)
            return tick
        if committed == tick_bytes and _read_optional(study.root / "held" / name) == held_bytes:
            return replace(tick, outcome="unchanged")
        _keep_conflict(study.root / "conflicts", tick.slot, tick_bytes, held_bytes)
    except OSError:
        raise StudyError("unwritable") from None
    return replace(tick, outcome="conflict")


def _read_optional(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _keep_conflict(directory: Path, slot: int, tick_bytes: bytes, held_bytes: bytes | None) -> None:
    digest = hashlib.sha256(tick_bytes + b"\0" + (held_bytes or b"")).hexdigest()
    stem = f"{slot}-{digest[:16]}"
    if (directory / f"{stem}.tick.json").exists():
        return
    if len(list(directory.glob(f"{slot}-*.tick.json"))) >= MAX_CONFLICTS_PER_SLOT:
        raise StudyError("conflict-cap")
    if held_bytes is not None:
        _write_slot(directory, f"{stem}.held.json", held_bytes)
    _write_slot(directory, f"{stem}.tick.json", tick_bytes)


def _write_slot(directory: Path, name: str, data: bytes) -> None:
    try:
        _private_dir(directory)
    except FileExistsError:
        pass
    _write_private(directory / name, data)


SealReason = Literal[
    "incompatible-settings", "interrupted", "conflicting-duplicate", "missing-history", "decisive-miss",
    "reconstruction-mismatch",
]
_Problem = tuple[SealReason, int | None]
_LAYOUT = frozenset({"key", "study.json", "ticks", "held", "conflicts"})
_SLOT_FILE = re.compile(r"(0|[1-9][0-9]*)\.json")
_CONFLICT_FILE = re.compile(r"(0|[1-9][0-9]*)-[0-9a-f]{16}\.(tick|held)\.json")
_HEADER = frozenset({"schema", "settings", "slot", "at"})


@dataclass(frozen=True)
class Seal:
    status: Literal["sealed", "failed"]
    reason: SealReason | None = None
    slot: int | None = None


def seal_study(root: Path, settings: StudySettings, out: Path) -> Seal:
    if os.path.lexists(out):
        raise StudyError("exists")
    if out.resolve().is_relative_to(root.resolve()):
        raise StudyError("inside-study")
    last = int((settings.window_stop - settings.window_start) // settings.cadence_seconds)
    try:
        study: Study | None = open_study(root, settings)
    except SettingsMismatch:
        study = None
    try:
        tmp = Path(tempfile.mkdtemp(dir=out.parent, prefix=f".{out.name}."))
    except OSError:
        raise StudyError("unwritable") from None
    try:
        os.chmod(tmp, 0o700)
        if study is None:
            problems: list[_Problem] = [("incompatible-settings", None)]
        else:
            scope = [pseudonym(study.key, "project", p.casefold()) for p in settings.projects]
            timeline = _Timeline(tmp, scope, settings)
            try:
                problems, ok, missed = _scan(study, settings, last, timeline)
            except OSError:
                raise StudyError("unreadable") from None
        if problems:
            reason, slot = min(
                problems, key=lambda p: (get_args(SealReason).index(p[0]), -1 if p[1] is None else p[1]),
            )
            seal = Seal("failed", reason, slot)
            body: dict[str, object] = {"schema": 1, "status": "failed", "reason": reason, "slot": slot}
            for directory in tmp.glob("project-*"):
                shutil.rmtree(directory)
        else:
            seal = Seal("sealed")
            body = {
                "schema": 1, "status": "sealed", "spec": settings.spec.digest,
                "slots": {"expected": last + 1, "ok": ok, "missed": missed},
                "attempts": list(timeline.roster.values()),
                "facts": {"clamped": timeline.clamped, "revisions": len(timeline.revised)},
                "excluded": timeline.excluded,
                "census": timeline.census(),
            }
            for n in timeline.projects.values():
                _write_private(tmp / f"project-{n}" / "held-outcomes.json", _canonical(timeline.ledger(n)))
        _write_private(tmp / "seal.json", _canonical(body))
        os.rename(tmp, out)
    except BaseException as failure:
        shutil.rmtree(tmp, ignore_errors=True)
        if isinstance(failure, OSError):
            raise StudyError("unwritable") from None
        raise
    return seal


class _Malformed(ValueError):
    pass


@dataclass(frozen=True)
class _Row:
    attempt: str
    pr: str | None
    runner: str
    role: LaneKind
    number: int
    progress: LaneProgress | None
    record: ObservationRecord | None


_PROBE = Attempt("probe", "probe", 1, "probe")


def _parse_row(row: dict) -> _Row | Literal["unidentified", "unknown-role"]:
    try:
        attempt, pr, runner, role, number, progress, record = (
            row[name] for name in ("attempt", "pr", "runner", "role", "number", "progress", "record")
        )
    except KeyError:
        raise _Malformed from None
    if attempt is None:
        return "unidentified"
    if (
        not (pr is None or isinstance(pr, str)) or not isinstance(runner, str) or not _RUNNER.fullmatch(runner)
        or not (role is None or isinstance(role, str)) or type(number) is not int or number < 1
    ):
        raise _Malformed
    if role not in get_args(LaneKind):
        return "unknown-role"
    return _Row(
        attempt, pr, runner, role, number,
        None if progress is None else _parse_progress(progress), None if record is None else _parse_record(record),
    )


def _parse_progress(raw: object) -> LaneProgress:
    if not isinstance(raw, dict) or raw.keys() & _IDENTITY_KEYS:
        raise _Malformed
    try:
        progress, _ = _parse_payload({**raw, **asdict(_PROBE)}, _PROBE, activity_observable=True)
    except (KeyError, TypeError, ValueError):
        raise _Malformed from None
    if progress is None or (
        "heartbeat_at" in raw and progress.heartbeat_at is None
    ) or (raw.keys() & {"provider_state", "provider_state_at"} and progress.provider is None):
        raise _Malformed
    return progress


def _parse_record(raw: object) -> ObservationRecord:
    if not isinstance(raw, dict) or raw.keys() & _IDENTITY_KEYS:
        raise _Malformed
    try:
        return _parse_observation({**raw, **asdict(_PROBE)}, _PROBE)
    except (KeyError, TypeError, ValueError):
        raise _Malformed from None


_Read = ReadTally | Literal["poll-missed"]
_HEALTHY = ReadTally(listed=True)
_FAILING: dict[str, _Read] = {
    "list-failed": ReadTally(), "fetch-failed": ReadTally(listed=True, fetch_failed=1), "poll-missed": "poll-missed",
}


def _reads(record: ObservationRecord, after: float) -> dict[float, tuple[_Read, bool]]:
    """Each read time maps to its read and whether the worker made it.

    A failing read wins a shared instant: a quiet may end exactly when a gap opens. Filler reads at `quiet_floor`
    spacing replace evicted quiet intervals; the worker never made them. They fall only after `after`, so they are
    never late facts.
    """
    if not _rebuildable(record):
        return {}
    holes = _holes(record)
    reads: dict[float, tuple[_Read, bool]] = {}
    if (floor := record.quiet_floor) > 0:
        for start, end in holes:
            reads.update(
                (at, (_HEALTHY, False))
                for k in range(1, math.ceil((end - start) / floor)) if (at := start + k * floor) > after
            )
    healthy = {at for quiet in record.quiet for at in (quiet.started_at, quiet.ended_at)}
    healthy.update(gap.closed_at for gap in record.gaps if gap.closed_at is not None)
    healthy.update(at for at in (record.last_healthy_at, record.first_read_at) if at is not None)
    reads.update(dict.fromkeys(healthy, (_HEALTHY, True)))
    reads.update((gap.opened_at, (_FAILING[gap.cause], True)) for gap in record.gaps)
    return reads


def _rebuildable(record: ObservationRecord) -> bool:
    return "unknown:not-recorded" not in (record.first_gap_at, record.first_read_at, record.quiet) and (
        _holes(record) is not None
    )


def _read_fact(read: _Read) -> object:
    if read == "poll-missed":
        return read
    return {"read": {"listed": read.listed, **({"fetch_failed": read.fetch_failed} if read.fetch_failed else {})}}


class _Timeline:
    def __init__(self, out: Path, scope: list[str], settings: StudySettings) -> None:
        self.out = out
        self.projects = {project: n for n, project in enumerate(sorted(scope), 1)}
        self.resolution = settings.resolution_seconds
        self.stale_after = settings.stale_after
        self.start = settings.window_start
        self.cadence = settings.cadence_seconds
        self.previous = -math.inf
        self.roster: dict[tuple[str, str], dict[str, object]] = {}
        self.prs: dict[tuple[str, str], int] = {}
        self.sealed: dict[tuple[tuple[str, str], str], tuple[object, float | None]] = {}
        self.revised: set[tuple[tuple[str, str], str]] = set()
        self.read_times: dict[tuple[str, str], set[float]] = {}
        self.emitted: dict[tuple[str, str], dict[str, Observation]] = {}
        self.unclamped: dict[tuple[str, str], dict[str, Observation]] = {}
        self.clamped = 0
        self.excluded = {"unidentified": 0, "unknown-role": 0}
        self.last_lanes: dict[tuple[str, str], list[dict]] = {}
        self.final: set[tuple[str, str]] = set()
        self.evidence: dict[tuple[str, str], _Evidence] = {}
        self.polls: list[float] = []
        self.unknown_role: set[tuple[str, str | None]] = set()
        self.unidentified = 0
        self.unread: set[tuple[str, str]] = set()
        self.recorders: dict[str, str] = {}
        self.contested: set[str] = set()
        try:
            for n in self.projects.values():
                _private_dir(out / f"project-{n}")
                _private_dir(out / f"project-{n}" / "snapshots")
        except OSError:
            raise StudyError("unwritable") from None

    def tick(self, slot: int, at: float, projects: dict[str, list[dict]]) -> bool:
        """Return False when replaying the emitted facts would see an attempt differently from the exported inputs."""
        parsed = {project: [_parse_row(row) for row in rows] for project, rows in projects.items()}
        documents = {}
        faithful = True
        self.polls.append(at)
        unidentified = 0
        for project, n in self.projects.items():
            listed = []
            present = set()
            for raw, row in zip(projects[project], parsed[project]):
                if isinstance(row, str):
                    self.excluded[row] += 1
                    if row == "unknown-role":
                        self.unknown_role.add((project, raw["attempt"]))
                    else:
                        unidentified += 1
                    continue
                key = (project, row.attempt)
                present.add(key)
                recorder = raw.get("recorder")
                if not isinstance(recorder, str):
                    raise _Malformed
                if raw["input_reason"] == "lane-identity-conflict" or self.recorders.setdefault(
                    recorder, project,
                ) != project:
                    self.contested.add(recorder)
                if recorder in self.contested:  # The recorder path has no project, so no later read proves ownership.
                    row = replace(row, progress=None, record=None)
                first = key not in self.roster
                if first:
                    self._enroll(key, n, row, slot)
                if row.record is None or not _rebuildable(row.record):
                    self.unread.add(key)
                facts = [] if row.progress is None else self._facts(key, row.progress, at)
                true = list(facts)
                if row.record is not None:
                    more, more_true = self._read_facts(key, row.record, at)
                    facts += more
                    true += more_true
                emitted = self.emitted.setdefault(key, {})
                for fact in facts:
                    emitted.setdefault(_canonical(fact).decode(), _observation("", _PROBE, fact))
                unclamped = self.unclamped.setdefault(key, {})
                for fact in true:
                    unclamped.setdefault(_canonical(fact).decode(), _observation("", _PROBE, fact))
                faithful &= self._faithful(row, emitted.values(), unclamped.values(), at)
                if first or facts:
                    entry = self.roster[key]
                    ordinal = entry["ordinal"]
                    identity = asdict(Attempt(ordinal, ordinal, entry["number"], entry["runner"]))
                    listed.append((int(ordinal[1:]), {"attempt": identity, "role": entry["role"], "facts": facts}))
            for key, emitted in self.emitted.items():
                if key[0] == project and key not in present:
                    faithful &= self._faithful(None, emitted.values(), (), at)
            documents[n] = {"at": at, "attempts": [item for _, item in sorted(listed, key=lambda pair: pair[0])]}
        self.unidentified = max(self.unidentified, unidentified)
        self.previous = at
        try:
            for n, document in documents.items():
                _write_private(self.out / f"project-{n}" / "snapshots" / f"{slot}.json", _canonical(document))
        except OSError:
            raise StudyError("unwritable") from None
        return faithful

    def _enroll(self, key: tuple[str, str], project: int, row: _Row, slot: int) -> None:
        ordinal = f"a{len(self.roster) + 1}"
        pr = None if row.pr is None else self.prs.setdefault((key[0], row.pr), len(self.prs) + 1)
        self.roster[key] = {
            "ordinal": ordinal, "project": project, "pr": pr, "runner": row.runner, "role": row.role,
            "number": row.number, "stratum": stratum_of(Attempt(ordinal, ordinal, row.number, row.runner)),
            "first_slot": slot,
        }

    def _facts(self, key: tuple[str, str], progress: LaneProgress, at: float) -> list[dict[str, object]]:
        q = self._quantize
        seen: list[tuple[str, object, float | None, float | None, float | None]] = [
            (m.name, m.name, q(t), None, None) for m, t in sorted(progress.observed.items())
        ]
        if progress.launch_failure is not None:
            seen.append(("launch_failure", {"launch_failure": progress.launch_failure.value}, None, None, None))
        if (stop := progress.stop) is not None:
            t = q(stop.observed_at)
            seen.append(("stop", {"stop": stop.reply_class, "at": t}, t, None, None))
        if (provider := progress.provider) is not None:
            t = q(provider.observed_at)
            seen.append(("provider", {"provider": provider.state, "at": t}, t, None, t))
        if progress.heartbeat_at is not None:
            t = q(progress.heartbeat_at)
            seen.append(("heartbeat", "heartbeat", None, t, t))
        if progress.observer == "unavailable":
            seen.append(("observer-unavailable", "observer-unavailable", None, None, None))
        facts = []
        for name, fact, worker, produced, advance in seen:
            value = (fact, worker, produced)
            known = self.sealed.get((key, name))
            if known is not None and known[0] == value:
                continue
            if known is not None and not (advance is not None and advance > known[1]):
                self.revised.add((key, name))
                continue
            self.sealed[(key, name)] = (value, advance)
            candidate = next(t for t in (worker, produced, at) if t is not None)
            if self.previous < candidate <= at:
                seen_at = candidate
            else:
                seen_at = at
                self.clamped += 1
            facts.append({"seen_at": seen_at, "worker_seen_at": worker, "produced_at": produced, "fact": fact})
        return facts

    def _read_facts(
        self, key: tuple[str, str], record: ObservationRecord, at: float,
    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        """Return the read facts as emitted and as they would be at their own worker times, before any clamping."""
        known = self.read_times.setdefault(key, set())
        new = {t: read for t, read in _reads(record, self.previous).items() if t not in known}
        known.update(new)
        facts: list[dict[str, object]] = []
        true: list[dict[str, object]] = []
        for t, (read, made) in sorted(new.items(), key=lambda item: item[0]):
            worker = self._quantize(t)
            late = not self.previous < worker <= at
            fact = {"seen_at": at if late else worker, "worker_seen_at": worker if made else None,
                    "produced_at": None, "fact": _read_fact(read)}
            true.append({**fact, "seen_at": worker})
            if fact not in facts:
                facts.append(fact)
                self.clamped += late
        return facts, true

    def _faithful(
        self, row: _Row | None, emitted: Iterable[Observation], unclamped: Iterable[Observation], at: float,
    ) -> bool:
        """Replay the deduplicated facts at their emitted times and compare visibility with the exported inputs.

        With progress held fixed, clamping a late read to the poll that first carried it must also leave blind time as
        replaying every read at its own time would count it. A poll without a bound observation record is unknown to
        the watch, so replay must not see the attempt either.
        """
        probe = StageKey("", _PROBE)
        replayed = replay(emitted, probe, at, stale_after=self.stale_after)
        if row is None or row.progress is None or row.record is None:
            return replayed.visibility not in ("visible", "recovered")
        exported = stage_clock(row.progress, row.record, project="", cutoff=at, stale_after=self.stale_after)
        return exported.state != "waiting" or (
            exported.visibility == replayed.visibility
            and replayed.blind == replay(unclamped, probe, at, stale_after=self.stale_after).blind
        )

    def _quantize(self, t: float) -> float:
        return float(math.ceil(t / self.resolution) * self.resolution)

    def hold(self, projects: dict[str, list[dict]]) -> None:
        held = {
            (project, entry["attempt"]): entry["lanes"] for project, entries in projects.items() for entry in entries
        }
        self.final = held.keys() & self.roster.keys()
        for key in self.final:
            self.last_lanes[key] = held[key]
            self.evidence[key] = _evidence(held[key], self.evidence.get(key, _NO_EVIDENCE))

    def _outcomes(self) -> dict[tuple[str, str], HeldOutcome]:
        return {
            key: _outcome(
                self.last_lanes[key], key in self.final, self.start + entry["first_slot"] * self.cadence,
                self._quantize, self.evidence[key],
            )
            for key, entry in self.roster.items()
        }

    def ledger(self, project: int) -> list[dict[str, object]]:
        outcomes = self._outcomes()
        rows = []
        for key, entry in sorted(self.roster.items(), key=lambda item: int(item[1]["ordinal"][1:])):
            if entry["project"] != project:
                continue
            ordinal = entry["ordinal"]
            held = outcomes[key]
            rows.append({
                "attempt": asdict(Attempt(ordinal, ordinal, entry["number"], entry["runner"])),
                "pr": f"pr{entry['pr'] or 0}", "kind": held.kind,
                "launched_at": held.launched_at, "ended_at": held.ended_at,
            })
        return rows

    def census(self) -> dict[str, dict[str, int]]:
        """Count roster attempts by launch, censoring and what the source left unknown, never by scored outcome."""
        launched = dict.fromkeys(
            ("total", "carry-in", "in-window", "retry", "base-check", "cancelled", "censored", "short"), 0,
        )
        unlaunched = {"launch-refused": 0, "never-launched": 0}
        lifecycle = 0
        for key, held in self._outcomes().items():
            evidence = self.evidence[key]
            lifecycle += _unreadable(self.last_lanes[key], evidence)
            if held.kind in unlaunched:
                unlaunched[held.kind] += 1
                continue
            entry = self.roster[key]
            raw = _launch(evidence)
            carried = raw is not None and raw < self.start
            launched["total"] += 1
            launched["carry-in"] += carried
            launched["in-window"] += not carried
            launched["retry"] += entry["number"] > 1
            launched["base-check"] += entry["role"] == "base-check"
            launched["cancelled"] += held.kind == "cancelled"
            launched["censored"] += held.kind in _CENSORED
            launched["short"] += not any(held.active_at(at) for at in self.polls)
        return {
            "launched": launched,
            "no-launch": unlaunched,
            "unscored": {"unknown-role": len(self.unknown_role), "unidentified": self.unidentified},
            "unknown": {"reads": len(self.unread), "lifecycle": lifecycle},
        }


_OPEN = frozenset({"launching", "running"})
_INVOKED = frozenset({"running", "reported", "timed-out"})
_WORST = ("launching", "running", "timed-out", "gap", "dropped", "cancelled", "reported")
_FINISHED: dict[str, OutcomeKind] = {"reported": "pass", "timed-out": "timeout", "cancelled": "cancelled"}


class _Evidence(NamedTuple):
    called: float | None
    provisional: float | None
    started: float | None
    untimed: bool


_NO_EVIDENCE = _Evidence(None, None, None, False)
_REFUSED = ("brief-refused", "launch-failed")


def _evidence(lanes: list[dict], earlier: _Evidence = _NO_EVIDENCE) -> _Evidence:
    """Fold one held slot's invocation evidence into every earlier slot's: earliest launch call, earliest call seen
    only while launching, earliest invoked start, and whether an invoked lane showed neither. A later slot's lanes
    never erase an earlier invocation, but a confirmed refusal discards the call the worker stamps before launching
    and clears on refusal."""
    calls = [(lane["state"] == "launching", lane["launch_called_at"]) for lane in lanes]
    called = [t for launching, t in calls if t is not None and not launching]
    provisional = [t for launching, t in calls if t is not None and launching]
    started = [lane["started_at"] for lane in lanes if lane["state"] in _INVOKED and lane["started_at"] is not None]
    return _Evidence(
        _earliest(called, earlier.called),
        None if _refuses(lanes) else _earliest(provisional, earlier.provisional),
        _earliest(started, earlier.started),
        any(map(_untimed, lanes)) or earlier.untimed,
    )


def _refuses(lanes: list[dict]) -> bool:
    return all(lane["launch_called_at"] is None and lane["state"] not in _INVOKED for lane in lanes) and any(
        lane["state"] in ("gap", "dropped") or lane["reason_class"] in _REFUSED for lane in lanes
    )


def _untimed(lane: dict) -> bool:
    return lane["state"] in _INVOKED and lane["launch_called_at"] is None and lane["started_at"] is None


def _earliest(times: list[float], earlier: float | None) -> float | None:
    return min(times if earlier is None else [*times, earlier], default=None)


def _launch(evidence: _Evidence) -> float | None:
    calls = [t for t in (evidence.called, evidence.provisional) if t is not None]
    return min(calls) if calls else evidence.started


def _unreadable(lanes: list[dict], evidence: _Evidence) -> bool:
    return evidence.untimed and _launch(evidence) is None or any(
        lane["state"] == "unrecognized" or lane["lifecycle_unreadable"] or _untimed(lane) for lane in lanes
    )


def _outcome(
    lanes: list[dict], present: bool, first_at: float, quantize: Callable[[float], float],
    evidence: _Evidence | None = None,
) -> HeldOutcome:
    states = {lane["state"] for lane in lanes}
    evidence = _evidence(lanes) if evidence is None else evidence
    raw = _launch(evidence)
    launched = None if raw is None else quantize(raw)
    if _unreadable(lanes, evidence):
        if launched is None and not evidence.untimed and "unrecognized" not in states and any(
            lane["reason_class"] in _REFUSED for lane in lanes
        ):
            return HeldOutcome("launch-refused")
        return HeldOutcome("incomplete", first_at if launched is None else launched)
    if launched is None:
        refused = states & {"gap", "dropped"} or any(lane["reason_class"] in _REFUSED for lane in lanes)
        return HeldOutcome("launch-refused" if refused else "never-launched")
    worst = min(states, key=_WORST.index)
    if worst in _OPEN:
        return HeldOutcome("active" if present else "incomplete", launched)
    finished = [lane["finished_at"] for lane in lanes]
    ended = None if worst not in _FINISHED or None in finished else quantize(max(finished))
    if ended is None or ended < launched:
        return HeldOutcome("incomplete", launched)
    return HeldOutcome(_FINISHED[worst], launched, ended)


def _scan(
    study: Study, settings: StudySettings, last: int, timeline: _Timeline,
) -> tuple[list[_Problem], list[int], list[int]]:
    problems: list[_Problem] = []
    files: dict[str, set[int]] = {"ticks": set(), "held": set()}
    halves: dict[str, set[str]] = {"tick": set(), "held": set()}
    with os.scandir(study.root) as entries:
        for entry in entries:
            if entry.name not in _LAYOUT:
                problems.append(("interrupted", None))
            elif entry.name in files or entry.name == "conflicts":
                if not entry.is_dir(follow_symlinks=False):
                    problems.append(("interrupted", None))
                    continue
                pattern = _CONFLICT_FILE if entry.name == "conflicts" else _SLOT_FILE
                with os.scandir(entry.path) as inner:
                    for item in inner:
                        match = pattern.fullmatch(item.name)
                        if not match or not item.is_file(follow_symlinks=False) or int(match[1]) > last:
                            problems.append(("interrupted", None))
                        elif entry.name == "conflicts":
                            halves[match[2]].add(item.name.rsplit(".", 2)[0])
                        else:
                            files[entry.name].add(int(match[1]))
    for stem in halves["tick"]:
        problems.append(("conflicting-duplicate", int(stem.split("-")[0])))
    for stem in halves["held"] - halves["tick"]:
        problems.append(("interrupted", int(stem.split("-")[0])))

    scope = set(timeline.projects)
    spans: dict[tuple[str, str], list[float]] = {}
    unnamed: list[list[float]] = []
    ok: list[int] = []
    missed: list[int] = []
    for slot in range(last + 1):
        if slot not in files["ticks"]:
            problems.append(("missing-history", slot))
            if slot in files["held"]:
                problems.append(("interrupted", slot))
            continue
        at = float(settings.window_start + slot * settings.cadence_seconds)
        tick = _read_canonical(study.root / "ticks" / f"{slot}.json")
        held = _read_canonical(study.root / "held" / f"{slot}.json") if slot in files["held"] else None
        fault = _tick_fault(tick, held, study.settings, slot, at, scope)
        if fault is not None:
            problems.append((fault, slot))
            continue
        if held is None:
            missed.append(slot)
            continue
        try:
            if not timeline.tick(slot, at, tick["projects"]):
                problems.append(("reconstruction-mismatch", slot))
        except _Malformed:
            problems.append(("interrupted", slot))
            continue
        ok.append(slot)
        timeline.hold(held["projects"])
        for project, entries in held["projects"].items():
            for entry in entries:
                span = _span(entry["lanes"])
                if entry["attempt"] is None:
                    unnamed.append(span)
                else:
                    known = spans.setdefault((project, entry["attempt"]), span)
                    known[:] = [min(known[0], span[0]), span[1]]
    active = [*spans.values(), *unnamed]
    cadence = settings.cadence_seconds
    for slot in missed:
        at = settings.window_start + slot * cadence
        if not any(later > slot for later in ok) or any(
            start <= at and end > at - cadence for start, end in active
        ):
            problems.append(("decisive-miss", slot))
    return problems, ok, missed


def _read_canonical(path: Path) -> object:
    if path.lstat().st_size > MAX_FILE_BYTES:
        return None
    raw = path.read_bytes()
    try:
        value = json.loads(raw)
        return value if _canonical(value) == raw else None
    except (ValueError, RecursionError):
        return None


def _header_fault(body: object, settings: str, slot: int, at: float) -> SealReason | None:
    if not isinstance(body, dict) or not _HEADER <= body.keys():
        return "interrupted"
    if body["settings"] != settings or (type(body["slot"]), body["slot"]) != (int, slot) or (
        type(body["at"]), body["at"]
    ) != (float, at):
        return "incompatible-settings"
    if (type(body["schema"]), body["schema"]) != (int, 1):
        return "interrupted"
    return None


def _tick_fault(
    tick: object, held: object, settings: str, slot: int, at: float, scope: set[str],
) -> SealReason | None:
    fault = _header_fault(tick, settings, slot, at)
    if fault is None and held is not None:
        fault = _header_fault(held, settings, slot, at)
    if fault is not None:
        return fault
    if tick.get("status") == "missed":
        if tick.keys() != _HEADER | {"status", "reason"} or tick["reason"] not in get_args(TickReason):
            return "interrupted"
        return None if held is None else "interrupted"
    if (
        held is None or tick.get("status") != "ok" or tick.keys() != _HEADER | {"status", "projects"}
        or held.keys() != _HEADER | {"projects"}
        or not _rows_by_project(tick["projects"], scope, {"attempt"})
        or not _rows_by_project(held["projects"], scope, {"attempt", "lanes"}, exact=True)
        or any(
            [row["attempt"] for row in tick["projects"][project]]
            != [entry["attempt"] for entry in held["projects"][project]]
            for project in scope
        )
        or not all(
            isinstance(entry["lanes"], list) and all(isinstance(lane, dict) for lane in entry["lanes"])
            for entries in held["projects"].values() for entry in entries
        )
    ):
        return "interrupted"
    return None


def _rows_by_project(projects: object, scope: set[str], keys: set[str], *, exact: bool = False) -> bool:
    return isinstance(projects, dict) and projects.keys() == scope and all(
        isinstance(rows, list) and all(
            isinstance(row, dict) and (row.keys() == keys if exact else keys <= row.keys())
            and (row["attempt"] is None or isinstance(row["attempt"], str))
            for row in rows
        )
        for rows in projects.values()
    )


def _span(lanes: list[dict]) -> list[float]:
    def start(lane: dict) -> float:
        for name in ("launch_called_at", "started_at"):
            if _real(lane.get(name)):
                return lane[name]
        return -math.inf
    finished = [lane.get("finished_at") for lane in lanes]
    end = max(finished, default=math.inf) if all(_real(value) for value in finished) else math.inf
    return [min(map(start, lanes), default=-math.inf), end]
