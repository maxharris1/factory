from __future__ import annotations

import errno
import importlib
import os
import re
import secrets
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from lib import qa_browser_evidence
from lib import qa_capabilities as caps
from lib import qa_exploration, qa_fixture_db
from lib.brief.qa import Scenario as LaneScenario
from lib.factory_md import QA_RUNNERS, QaConfig
from lib.qa_capabilities import INAPPLICABLE, MEASURED, UNAVAILABLE, Capability
from lib.qa_env_manifest import (
    MANIFEST_ORIGINS,
    ClaimRequirement,
    EnvironmentManifest,
    ManifestOrigin,
    ScratchResources,
    build_manifest,
    overlaps_production_state,
    probe_job_for,
    production_state_dirs,
    scope_for_lane,
    valid_scratch_path,
)
from lib.qa_fixture_db import FixtureRefused, LaneHandle, TableStat
from lib.qa_observations import DETAIL_CAP, Observations
from lib.qa_storage import check_id
from lib.redact import redact

_REVISION = re.compile(r"[0-9a-f]{40}")
_CAPABILITIES = frozenset({caps.APP_SERVICES, caps.FIXTURES, caps.DATASTORE, caps.BROWSER, caps.ARTIFACTS})
_STATUSES = frozenset({MEASURED, UNAVAILABLE, INAPPLICABLE})
_BOUND_FIELDS = ("revision", "run_id", "lane", "attempt", "runner", "owner")
# Linux proc(5): fields after the last ')' start at field 3 (state), so field 22 (starttime) is index 19.
_STARTTIME_AFTER_COMM = 19
_DEAD_PROC_STATES = frozenset({b"Z", b"X", b"x"})
_PROBE_ORDER = (caps.APP_SERVICES, caps.BROWSER, caps.ARTIFACTS, caps.DATASTORE, caps.FIXTURES)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_HTTP_TIMEOUT_SECONDS = 5
_BROWSER_TIMEOUT_MS = 10_000
_BROWSER_EXPECTED = ({"kind": "navigation", "method": "GET", "status": 200},)
_REQUIRED_BROWSER_SIGNALS = ("response", "console")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FixtureOp = Callable[[LaneHandle, Mapping[str, str] | None], None]
_FixtureResult = tuple[str, str, dict[str, object] | None]
_ResetResult = tuple[str, str, dict[str, object] | None, dict[str, TableStat] | None]


def _valid_baseline(value: object) -> bool:
    return isinstance(value, Mapping) and all(
        type(name) is str and isinstance(stat, TableStat) for name, stat in value.items()
    )


def _check_int(value: object, what: str, *, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError(f"{what} must be an integer >= {minimum}")
    return value


def _clean_reason(text: object) -> str:
    if type(text) is not str:
        raise ValueError("reason must be a string")
    return " ".join(redact(text).split())[:DETAIL_CAP]


def loopback_origin(url: str) -> tuple[str, str, int] | None:
    if type(url) is not str or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname
    if parts.scheme != "http" or "@" in parts.netloc or host is None or host not in _LOOPBACK_HOSTS or port == 0:
        return None
    return parts.scheme, host, port or 80


def _format_loopback_origin(origin: tuple[str, str, int]) -> str:
    scheme, host, port = origin
    netloc_host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{netloc_host}:{port}"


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
    observations: Observations | None = None
    manifest: EnvironmentManifest | None = None
    measured_origin: str | None = None
    measured_baseline: Mapping[str, TableStat] | None = None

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
        if self.observations is not None and not isinstance(self.observations, Observations):
            raise ValueError("observations must be Observations")
        if self.manifest is not None:
            if not isinstance(self.manifest, EnvironmentManifest):
                raise ValueError("manifest must be an EnvironmentManifest")
            scope = (self.manifest.lane, self.manifest.run_id, self.manifest.runner, self.manifest.origin)
            if scope != (self.binding.lane, self.binding.run_id, self.binding.runner, self.binding.origin):
                raise ValueError("manifest belongs to another lane, run, runner or origin")
        if self.measured_origin is not None:
            parsed = loopback_origin(self.measured_origin)
            if parsed is None or self.measured_origin != _format_loopback_origin(parsed):
                raise ValueError("measured_origin must be a canonical loopback http origin")
            if not any(item.capability == caps.APP_SERVICES and item.status == MEASURED for item in self.measured):
                raise ValueError("measured_origin requires measured app services")
        if self.measured_baseline is not None:
            if not _valid_baseline(self.measured_baseline):
                raise ValueError("measured_baseline must map table names to TableStat")
            if not any(item.capability == caps.FIXTURES and item.status == MEASURED for item in self.measured):
                raise ValueError("measured_baseline requires measured fixtures")
            object.__setattr__(self, "measured_baseline", MappingProxyType(dict(self.measured_baseline)))

    def receipt(self) -> dict[str, object]:
        receipt: dict[str, object] = {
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
        if self.manifest is not None:
            receipt["manifest"] = self.manifest.receipt()
        return receipt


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


def gate_exploration(
    measurement: LaneMeasurement,
    expected: LaneBinding,
    found: qa_exploration.Config | None,
    scenarios: Sequence[LaneScenario],
    qa: QaConfig,
    *,
    kind: str,
) -> qa_exploration.Offer | qa_exploration.Unavailable:
    if found is None:
        return qa_exploration.Unavailable("not requested")
    accepted = accept(measurement, expected)
    if isinstance(accepted, Stale):
        return qa_exploration.Unavailable(f"stale lane measurement ({', '.join(accepted.fields)})")

    failures = [
        f"{item.capability} unavailable: {item.reason}"
        for item in accepted.measured
        if item.status == UNAVAILABLE
    ]
    if failures:
        return qa_exploration.Unavailable("; ".join(failures))

    manifest = accepted.manifest
    statuses = {item.capability: item.status for item in accepted.measured}
    if manifest is None or {cap.name: cap.status for cap in manifest.capabilities} != statuses:
        return qa_exploration.Unavailable("manifest does not match the lane measurement")
    return qa_exploration.offer(found, scenarios, manifest, qa, kind=kind, attempt=expected.attempt)


class _Unavailable(Exception):
    pass


class DeadlineExceeded(TimeoutError):
    pass


def _remaining_seconds(deadline: float | None, clock: Callable[[], float]) -> float | None:
    if deadline is None:
        return None
    remaining = deadline - clock()
    if remaining <= 0:
        raise DeadlineExceeded("lane measurement deadline exceeded")
    return remaining


def _default_read_owner(binding: LaneBinding, target: LaneTarget) -> ScratchOwner:
    pid = binding.owner.pid
    if target.handle is not None:
        return ScratchOwner.read(pid, target.handle, env=target.env)
    started = _parse_proc_stat_started(Path(f"/proc/{pid}/stat").read_bytes())
    return ScratchOwner(pid=pid, started=started, root=binding.owner.root)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def _default_http_get(url: str, *, timeout: float = _HTTP_TIMEOUT_SECONDS) -> int:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        exc.close()
        return int(exc.code)


@contextmanager
def _default_open_page() -> Iterator[Any]:
    # Optional lane driver, deliberately absent from requirements.txt.
    sync_api = importlib.import_module("playwright.sync_api")
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context()
            try:
                page = context.new_page()
                page.set_default_timeout(_BROWSER_TIMEOUT_MS)
                yield page
            finally:
                context.close()
        finally:
            browser.close()


def _mutate_probe_table(handle: LaneHandle, env: Mapping[str, str] | None) -> None:
    with qa_fixture_db.open_readwrite(handle, env=env) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS qa_reset_probe (nonce TEXT)")
        conn.execute("INSERT INTO qa_reset_probe (nonce) VALUES (?)", (secrets.token_hex(16),))
        conn.commit()


def _restore_baseline(handle: LaneHandle, env: Mapping[str, str] | None) -> None:
    qa_fixture_db.restore(handle, env=env)


@dataclass(frozen=True)
class LaneTarget:
    base_url: str | None = None
    handle: LaneHandle | None = None
    artifact_dir: Path | str | None = None
    browser: bool = True
    env: Mapping[str, str] | None = None
    queue_db: Path | None = None
    baseline: Mapping[str, TableStat] | None = None

    def __post_init__(self) -> None:
        if self.base_url is not None and type(self.base_url) is not str:
            raise ValueError("base_url must be a string or None")
        if self.handle is not None and not isinstance(self.handle, LaneHandle):
            raise ValueError("handle must be a LaneHandle or None")
        if self.artifact_dir is not None and not isinstance(self.artifact_dir, (str, Path)):
            raise ValueError("artifact_dir must be a path or None")
        if type(self.browser) is not bool:
            raise ValueError("browser must be a bool")
        if self.env is not None and not isinstance(self.env, Mapping):
            raise ValueError("env must be a mapping or None")
        if self.queue_db is not None and not isinstance(self.queue_db, Path):
            raise ValueError("queue_db must be a Path or None")
        if self.baseline is not None and not _valid_baseline(self.baseline):
            raise ValueError("baseline must map table names to TableStat or be None")


@dataclass(frozen=True)
class LaneProbes:
    read_owner: Callable[[LaneBinding, LaneTarget], ScratchOwner] = _default_read_owner
    http_get: Callable[[str], int] = _default_http_get
    open_page: Callable[[], AbstractContextManager[Any]] = _default_open_page
    mutate: _FixtureOp = _mutate_probe_table
    restore: _FixtureOp = _restore_baseline

    def __post_init__(self) -> None:
        if not all(
            callable(probe) for probe in (self.read_owner, self.http_get, self.open_page, self.mutate, self.restore)
        ):
            raise ValueError("lane probes must be callable")


def _is_loopback_http(url: str) -> bool:
    return loopback_origin(url) is not None


def _probe_app_services(
    binding: LaneBinding,
    target: LaneTarget,
    probes: LaneProbes,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[str, str]:
    _remaining_seconds(deadline, clock)
    if target.base_url is None:
        return INAPPLICABLE, "no base_url configured"
    if not _is_loopback_http(target.base_url):
        return UNAVAILABLE, "base_url must be loopback http"
    try:
        owner = probes.read_owner(binding, target)
    except Exception as exc:
        if isinstance(exc, DeadlineExceeded) or (deadline is not None and clock() >= deadline):
            raise DeadlineExceeded("lane measurement deadline exceeded") from exc
        return UNAVAILABLE, f"scratch owner unavailable ({type(exc).__name__})"
    if owner != binding.owner:
        return UNAVAILABLE, "scratch owner changed"
    remaining = _remaining_seconds(deadline, clock)
    try:
        if remaining is not None and probes.http_get is _default_http_get:
            status = _default_http_get(target.base_url, timeout=min(_HTTP_TIMEOUT_SECONDS, remaining))
        else:
            status = probes.http_get(target.base_url)
    except Exception as exc:
        if isinstance(exc, DeadlineExceeded) or (deadline is not None and clock() >= deadline):
            raise DeadlineExceeded("lane measurement deadline exceeded") from exc
        return UNAVAILABLE, f"http probe failed ({type(exc).__name__})"
    _remaining_seconds(deadline, clock)
    if type(status) is not int or not 100 <= status <= 599:
        return UNAVAILABLE, "http probe returned invalid status"
    if 200 <= status < 300:
        return MEASURED, f"owner pid {binding.owner.pid} live; http {status}"
    return UNAVAILABLE, f"http {status}"


def _errno_name(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, type(exc).__name__)


def _check_artifact_isolation(path: Path, binding: LaneBinding, target: LaneTarget) -> None:
    env = os.environ if target.env is None else target.env
    try:
        qa_fixture_db.check_not_production((path,), env)
    except FixtureRefused:
        raise _Unavailable("artifact directory overlaps production state") from None
    if overlaps_production_state(path, production_state_dirs(target.env, target.queue_db)):
        raise _Unavailable("artifact directory overlaps production state")
    real = Path(os.path.realpath(path))
    lane_roots = {Path(os.path.realpath(binding.owner.root))}
    if target.handle is not None:
        lane_roots.add(Path(os.path.realpath(target.handle.root)))
    if any(real.is_relative_to(root) for root in lane_roots):
        raise _Unavailable("artifact directory is inside the lane scratch root")
    for directory in (real, *real.parents):
        try:
            os.stat(directory / qa_fixture_db.MARKER_NAME, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise _Unavailable("artifact directory is inside a fixture lane root")


def _same_file(a: os.stat_result, b: os.stat_result) -> bool:
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _single_regular_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _write_readback(dir_fd: int) -> int:
    name = f".qa-artifact-probe-{secrets.token_hex(8)}.tmp"
    nonce = secrets.token_hex(16).encode("ascii")
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
    try:
        try:
            written = os.fstat(fd)
            if not _single_regular_file(written):
                raise _Unavailable("artifact probe file is not a singly linked regular file")
            if os.write(fd, nonce) != len(nonce):
                raise _Unavailable("artifact write was short")
        finally:
            os.close(fd)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
        try:
            read = os.fstat(fd)
            if not _single_regular_file(read) or not _same_file(read, written):
                raise _Unavailable("artifact probe file changed before readback")
            data = os.read(fd, len(nonce) + 1)
        finally:
            os.close(fd)
        if data != nonce:
            raise _Unavailable("artifact readback did not match the write")
        return len(nonce)
    finally:
        try:
            os.unlink(name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass


def _probe_artifacts(binding: LaneBinding, target: LaneTarget) -> tuple[str, str, str | None]:
    try:
        if target.artifact_dir is None:
            raise _Unavailable("no artifact directory")
        raw = os.fspath(target.artifact_dir)
        if not raw or not valid_scratch_path(raw, binding.lane):
            raise _Unavailable("artifact directory is not an absolute path scoped to the lane")
        dir_path = Path(raw)
        _check_artifact_isolation(dir_path, binding, target)
        dir_fd = os.open(dir_path, _DIR_FLAGS)
        try:
            real_dir = Path(os.path.realpath(dir_path))
            if not _same_file(os.fstat(dir_fd), os.stat(real_dir)) or binding.lane not in real_dir.parts:
                raise _Unavailable("artifact directory changed or left the lane while probing")
            _check_artifact_isolation(real_dir, binding, target)
            size = _write_readback(dir_fd)
        finally:
            os.close(dir_fd)
    except _Unavailable as exc:
        return UNAVAILABLE, str(exc), None
    except DeadlineExceeded:
        raise
    except OSError as exc:
        return UNAVAILABLE, f"artifact probe failed ({_errno_name(exc)})", None
    return MEASURED, f"wrote and read back {size} bytes", raw


def _origin(url: object) -> tuple[str, str | None, int] | None:
    if type(url) is not str:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        return parts.scheme, parts.hostname, parts.port or 80
    except ValueError:
        return None


def _lane_document_problem(base_url: str, page: Any, main: Any) -> str | None:
    if main is None:
        return "browser navigate returned no main document"
    lane = _origin(base_url)
    urls = [main.url, page.url]
    request = main.request
    while request is not None:
        urls.append(request.url)
        request = request.redirected_from
    if any(_origin(url) != lane for url in urls):
        return "browser navigate left the lane origin"
    status = main.status
    if type(status) is not int or not 200 <= status < 300:
        return "browser main document was not 2xx"
    return None


def _probe_browser(
    target: LaneTarget,
    probes: LaneProbes,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[str, str, dict[str, object] | None]:
    _remaining_seconds(deadline, clock)
    if not target.browser:
        return INAPPLICABLE, "browser not requested", None
    if target.base_url is None:
        return INAPPLICABLE, "no base_url configured", None
    if not _is_loopback_http(target.base_url):
        return UNAVAILABLE, "base_url must be loopback http", None
    raw = None
    try:
        with probes.open_page() as page:
            remaining = _remaining_seconds(deadline, clock)
            with qa_browser_evidence.capture_action(page, "navigate", expected=_BROWSER_EXPECTED) as raw:
                if remaining is not None and remaining * 1000 < _BROWSER_TIMEOUT_MS:
                    main = page.goto(target.base_url, timeout=remaining * 1000)
                else:
                    main = page.goto(target.base_url)
            _remaining_seconds(deadline, clock)
            document_problem = _lane_document_problem(target.base_url, page, main)
    except Exception as exc:
        if isinstance(exc, DeadlineExceeded) or (deadline is not None and clock() >= deadline):
            raise DeadlineExceeded("lane measurement deadline exceeded") from exc
        if raw is None and isinstance(exc, ImportError):
            return UNAVAILABLE, f"no browser driver ({type(exc).__name__})", None
        report = None if raw is None else qa_browser_evidence.sanitize_report(raw)
        return UNAVAILABLE, f"browser probe failed ({type(exc).__name__})", report
    _remaining_seconds(deadline, clock)
    report = qa_browser_evidence.sanitize_report(raw)
    instrumentation = report["instrumentation"]
    missing = [signal for signal in _REQUIRED_BROWSER_SIGNALS if instrumentation[signal] != MEASURED]
    if missing:
        return UNAVAILABLE, f"browser {', '.join(missing)} listener unavailable", report
    if document_problem is not None:
        return UNAVAILABLE, document_problem, report
    kinds = [event["kind"] for event in report["observed"]]
    responses = kinds.count("navigation") + kinds.count("response")
    return MEASURED, f"navigate ok ({responses} responses, {kinds.count('console')} console)", report


def _fixture_gate(binding: LaneBinding, target: LaneTarget) -> tuple[str, str] | None:
    handle = target.handle
    if handle is None:
        return INAPPLICABLE, "no fixture database handle"
    try:
        qa_fixture_db.check(handle, env=target.env)
    except DeadlineExceeded:
        raise
    except Exception as exc:
        return UNAVAILABLE, f"fixture isolation refused ({type(exc).__name__})"
    if os.path.realpath(handle.root) != os.path.realpath(binding.owner.root):
        return UNAVAILABLE, "fixture root is not the scratch owner's root"
    if target.baseline is None:
        return UNAVAILABLE, "no claim-time baseline"
    return None


def _probe_isolation(binding: LaneBinding, target: LaneTarget) -> _FixtureResult:
    gate = _fixture_gate(binding, target)
    if gate is not None:
        return *gate, None
    handle, baseline = target.handle, target.baseline
    assert handle is not None and baseline is not None
    try:
        current = qa_fixture_db.aggregate(handle, env=target.env)
    except DeadlineExceeded:
        raise
    except Exception as exc:
        return UNAVAILABLE, f"fixture isolation failed ({type(exc).__name__})", None
    record = qa_fixture_db.evidence(handle, baseline, current)
    stale = qa_fixture_db.compare(baseline, current)
    if stale:
        return UNAVAILABLE, f"stale rows in {len(stale)} tables", record
    return MEASURED, f"{len(current)} tables match claim baseline", record


def _probe_reset(
    binding: LaneBinding,
    target: LaneTarget,
    probes: LaneProbes,
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> _ResetResult:
    _remaining_seconds(deadline, clock)
    gate = _fixture_gate(binding, target)
    if gate is not None:
        return *gate, None, None
    handle, raw_baseline, env = target.handle, target.baseline, target.env
    assert handle is not None and raw_baseline is not None
    baseline = dict(raw_baseline)
    mutated = False
    try:
        before = qa_fixture_db.aggregate(handle, env=env)
        _remaining_seconds(deadline, clock)
        probes.mutate(handle, env)
        mutated = True
        if not qa_fixture_db.compare(before, qa_fixture_db.aggregate(handle, env=env)):
            mutated = False
            return UNAVAILABLE, "probe mutation changed nothing", None, None
        mutated = False
        probes.restore(handle, env)
        _remaining_seconds(deadline, clock)
        after = qa_fixture_db.aggregate(handle, env=env)
    except Exception as exc:
        if mutated and (deadline is None or clock() < deadline):
            try:
                probes.restore(handle, env)
            except Exception:
                pass
        if isinstance(exc, DeadlineExceeded) or (deadline is not None and clock() >= deadline):
            raise DeadlineExceeded("lane measurement deadline exceeded") from exc
        return UNAVAILABLE, f"fixture reset failed ({type(exc).__name__})", None, None
    _remaining_seconds(deadline, clock)
    record = qa_fixture_db.evidence(handle, baseline, after)
    changed = qa_fixture_db.compare(baseline, after)
    if changed:
        return UNAVAILABLE, f"reset left {len(changed)} tables changed", record, None
    return MEASURED, f"reset restored {len(after)} tables to claim baseline", record, after


def measure(
    binding: LaneBinding,
    target: LaneTarget,
    qa: QaConfig,
    *,
    claims: Sequence[ClaimRequirement] = (),
    optional: Iterable[str] = (),
    probes: LaneProbes | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> LaneMeasurement:
    if not isinstance(binding, LaneBinding):
        raise ValueError("binding must be a LaneBinding")
    if not isinstance(target, LaneTarget):
        raise ValueError("target must be a LaneTarget")
    if not isinstance(qa, QaConfig):
        raise ValueError("qa must be a QaConfig")
    probes = LaneProbes() if probes is None else probes
    if not isinstance(probes, LaneProbes):
        raise ValueError("probes must be LaneProbes")
    if target.handle is not None and (target.handle.lane, target.handle.run_id) != (binding.lane, binding.run_id):
        raise ValueError("fixture handle belongs to another lane or run")
    paths = [binding.owner.root]
    if target.handle is not None:
        paths += [str(target.handle.root), str(target.handle.db)]
    state_dirs = production_state_dirs(target.env, target.queue_db)
    if any(overlaps_production_state(Path(path), state_dirs) for path in paths):
        raise ValueError("scratch path leaves the lane or overlaps production state")

    _remaining_seconds(deadline, clock)
    job = probe_job_for(binding.runner, qa, binding.lane, binding.run_id, browser=target.browser)
    app_services = _probe_app_services(binding, target, probes, deadline=deadline, clock=clock)
    browser_status, browser_reason, browser_report = _probe_browser(target, probes, deadline=deadline, clock=clock)
    _remaining_seconds(deadline, clock)
    artifacts_status, artifacts_reason, artifact_dir = _probe_artifacts(binding, target)
    _remaining_seconds(deadline, clock)
    isolation = _probe_isolation(binding, target)
    reset_status, reset_reason, reset_record, reset_baseline = _probe_reset(
        binding, target, probes, deadline=deadline, clock=clock,
    )
    results = {
        caps.APP_SERVICES: app_services,
        caps.BROWSER: (browser_status, browser_reason),
        caps.ARTIFACTS: (artifacts_status, artifacts_reason),
    }
    evidence: dict[str, dict[str, object]] = {}
    for name, (status, reason, record) in (
        (caps.DATASTORE, isolation),
        (caps.FIXTURES, (reset_status, reset_reason, reset_record)),
    ):
        if record is not None:
            try:
                qa_fixture_db.check_record(record)
            except FixtureRefused:
                status, reason, record = UNAVAILABLE, "fixture evidence refused", None
        results[name] = (status, reason)
        if record is not None:
            evidence[name] = record
    for limit in job.limitations:
        if limit.name in results and results[limit.name][0] != INAPPLICABLE:
            results[limit.name] = (UNAVAILABLE, limit.detail)
            evidence.pop(limit.name, None)

    measured_origin: str | None = None
    if results[caps.APP_SERVICES][0] == MEASURED and target.base_url is not None:
        parsed_origin = loopback_origin(target.base_url)
        if parsed_origin is not None:
            measured_origin = _format_loopback_origin(parsed_origin)
    measured_baseline: Mapping[str, TableStat] | None = None
    if results[caps.FIXTURES][0] == MEASURED and reset_baseline is not None:
        measured_baseline = MappingProxyType(dict(reset_baseline))

    measured = tuple(Measured(name, *results[name], binding) for name in _PROBE_ORDER)
    observations = Observations(
        capabilities=tuple(Capability(item.capability, item.status, item.reason) for item in measured),
        data=tuple(evidence.values()),
        browser=() if browser_report is None else (browser_report,),
        complete=True,
        diagnostics=(),
    )
    if artifact_dir is not None and results[caps.ARTIFACTS][0] == MEASURED:
        paths.append(artifact_dir)
    scratch = ScratchResources(binding.lane, binding.run_id, tuple(dict.fromkeys(paths)))
    manifest = build_manifest(job, observations, claims, optional=optional, origin=binding.origin, scratch=scratch)
    scoped = scope_for_lane(
        manifest,
        lane=binding.lane,
        run_id=binding.run_id,
        runner=binding.runner,
        origin=binding.origin,
        env=target.env,
        queue_db=target.queue_db,
    )
    return LaneMeasurement(
        binding=binding,
        measured=measured,
        observations=observations,
        manifest=scoped,
        measured_origin=measured_origin,
        measured_baseline=measured_baseline,
    )
