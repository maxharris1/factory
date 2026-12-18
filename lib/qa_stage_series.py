"""Freeze a stage-series study: owner-only files and a slug-free manifest fixed at init."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from lib.qa_stage_budget import BudgetPolicy
from lib.qa_stage_replay import ReplaySpec

MAX_SLOTS = 50_000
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
