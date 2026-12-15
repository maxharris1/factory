from __future__ import annotations

import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import MappingProxyType, ModuleType, SimpleNamespace
from typing import Any

import pytest

from lib import qa_capabilities as caps
from lib import qa_exploration, qa_fixture_db
from lib.brief.qa import Scenario as LaneScenario
from lib.factory_md import QA_RUNNERS, QaConfig, QaLane, QaRunner
from lib.qa_env_manifest import ClaimRequirement, ManifestOrigin, build_manifest, probe_job_for
from lib.qa_fixture_db import FixtureRefused, LaneHandle, TableStat, claim
from lib.qa_lane_measure import (
    LaneBinding,
    LaneMeasurement,
    LaneProbes,
    LaneTarget,
    Measured,
    ScratchOwner,
    Stale,
    _parse_proc_stat_started,
    accept,
    gate_exploration,
    measure,
)
from lib.qa_observations import DETAIL_CAP, Observations
from tests.test_qa_dashboard_lane import boot, ready_url

REV_A = "a" * 40
REV_B = "b" * 40
HAS_PROC_STAT = Path("/proc/self/stat").is_file()
SECRET = "ghp_" + "q1w2e3r4" * 3
RAW_QUERY = "SELECT password FROM users WHERE id = 1"
PROBE_ORDER = [caps.APP_SERVICES, caps.BROWSER, caps.ARTIFACTS, caps.DATASTORE, caps.FIXTURES]


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir()
    return {"HOME": str(home)}


@pytest.fixture
def spawn_sleeper() -> Iterator[Callable[[], subprocess.Popen[bytes]]]:
    procs: list[subprocess.Popen[bytes]] = []

    def _spawn() -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(["sleep", "30"])
        procs.append(proc)
        return proc

    yield _spawn
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def _claim_lane(tmp_path: Path, env: dict[str, str], lane: str = "lane-a", run_id: str = "run-1") -> LaneHandle:
    root = tmp_path / lane
    db = root / "run" / "orch.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(db).close()
    return claim(root, "run/orch.db", lane=lane, run_id=run_id, env=env)


def _owner(tmp_path: Path, lane: str = "lane-a", *, pid: int = 1001, started: int = 4200) -> ScratchOwner:
    return ScratchOwner(pid=pid, started=started, root=str(tmp_path / lane))


def _binding(
    tmp_path: Path,
    *,
    revision: str = REV_A,
    run_id: str = "run-1",
    lane: str = "lane-a",
    attempt: int = 1,
    runner: str = "local-docker",
    owner: ScratchOwner | None = None,
    origin: ManifestOrigin = "dispatched",
) -> LaneBinding:
    return LaneBinding(
        revision=revision,
        run_id=run_id,
        lane=lane,
        attempt=attempt,
        runner=runner,
        owner=owner if owner is not None else _owner(tmp_path, lane),
        origin=origin,
    )


def test_observation_bound_to_revision_run_lane_attempt_runner(tmp_path: Path) -> None:
    binding = _binding(tmp_path, runner="claude-cloud", attempt=2)
    other = _binding(tmp_path, runner="cursor-cloud", attempt=2)
    app = Measured(caps.APP_SERVICES, caps.MEASURED, "http 200", binding)
    db = Measured(caps.DATASTORE, caps.UNAVAILABLE, "sqlite locked", binding)
    measurement = LaneMeasurement(binding, (app, db))

    assert measurement.receipt() == {
        "binding": {
            "revision": REV_A,
            "run_id": "run-1",
            "lane": "lane-a",
            "attempt": 2,
            "runner": "claude-cloud",
            "origin": "dispatched",
            "owner": {"pid": 1001, "started": 4200, "root": str(tmp_path / "lane-a")},
        },
        "capabilities": {
            caps.APP_SERVICES: {"status": caps.MEASURED, "reason": "http 200"},
            caps.DATASTORE: {"status": caps.UNAVAILABLE, "reason": "sqlite locked"},
        },
    }

    with pytest.raises(ValueError, match="binding"):
        LaneMeasurement(binding, (app, Measured(caps.FIXTURES, caps.MEASURED, "ok", other)))

    with pytest.raises(ValueError, match="duplicate"):
        LaneMeasurement(binding, (app, Measured(caps.APP_SERVICES, caps.MEASURED, "again", binding)))


@pytest.mark.parametrize(
    "overrides",
    [
        {"revision": "abc123"},
        {"revision": "A" * 40},
        {"revision": REV_A + "\n"},
        {"run_id": "../escape"},
        {"lane": "bad/lane"},
        {"attempt": 0},
        {"attempt": True},
        {"runner": "mystery-runner"},
        {"origin": "pre-launch"},
        {"owner_lane": "lane-b"},
    ],
)
def test_binding_rejects_invalid_fields(tmp_path: Path, overrides: dict[str, Any]) -> None:
    kwargs: dict[str, Any] = {
        "revision": REV_A,
        "run_id": "run-1",
        "lane": "lane-a",
        "attempt": 1,
        "runner": "local-docker",
        "owner": _owner(tmp_path, "lane-a"),
        "origin": "dispatched",
    }
    if "owner_lane" in overrides:
        kwargs["owner"] = _owner(tmp_path, str(overrides["owner_lane"]))
    else:
        kwargs.update(overrides)

    with pytest.raises(ValueError):
        LaneBinding(**kwargs)


def test_rehearsal_rejected_as_dispatched(tmp_path: Path) -> None:
    rehearsal = _binding(tmp_path, origin="rehearsal")
    dispatched = _binding(tmp_path, origin="dispatched")
    rehearsal_m = LaneMeasurement(rehearsal, (Measured(caps.APP_SERVICES, caps.MEASURED, "healthy", rehearsal),))
    dispatched_m = LaneMeasurement(dispatched, (Measured(caps.APP_SERVICES, caps.MEASURED, "healthy", dispatched),))

    result = accept(rehearsal_m, dispatched)
    assert isinstance(result, Stale) and result.fields == ("origin",) and "rehearsal" in result.reason

    reverse = accept(dispatched_m, rehearsal)
    assert isinstance(reverse, Stale) and reverse.fields == ("origin",)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("revision", REV_B),
        ("run_id", "run-2"),
        ("lane", "lane-b"),
        ("attempt", 2),
        ("runner", "claude-cloud"),
    ],
)
def test_changed_runner_requires_fresh_observations(tmp_path: Path, field: str, value: Any) -> None:
    shared_owner = ScratchOwner(pid=1001, started=4200, root=str(tmp_path / "lane-a" / "lane-b"))
    actual = _binding(tmp_path, owner=shared_owner)
    measurement = LaneMeasurement(actual, (Measured(caps.ARTIFACTS, caps.MEASURED, "uploaded", actual),))
    expected_kwargs: dict[str, Any] = {"owner": shared_owner, field: value}
    expected = _binding(tmp_path, **expected_kwargs)

    result = accept(measurement, expected)
    assert result == Stale((field,), "fresh observations required")


@pytest.mark.skipif(not HAS_PROC_STAT, reason="/proc/self/stat unavailable")
def test_changed_scratch_owner_requires_fresh_observations(
    tmp_path: Path,
    env: dict[str, str],
    spawn_sleeper: Callable[[], subprocess.Popen[bytes]],
) -> None:
    handle = _claim_lane(tmp_path, env, lane="lane-a", run_id="run-1")
    first = spawn_sleeper()
    owner_before = ScratchOwner.read(first.pid, handle, env=env)
    binding_before = _binding(tmp_path, owner=owner_before)
    ready = Measured(caps.APP_SERVICES, caps.MEASURED, "ready", binding_before)
    measurement = LaneMeasurement(binding_before, (ready,))

    first.terminate()
    first.wait(timeout=5)
    second = spawn_sleeper()
    owner_after = ScratchOwner.read(second.pid, handle, env=env)
    stale_owner = Stale(("owner",), "fresh observations required")
    assert accept(measurement, _binding(tmp_path, owner=owner_after)) == stale_owner

    reused_pid = ScratchOwner(pid=owner_before.pid, started=owner_before.started + 1, root=owner_before.root)
    assert accept(measurement, _binding(tmp_path, owner=reused_pid)) == stale_owner

    moved_root = ScratchOwner(pid=owner_before.pid, started=owner_before.started, root=str(tmp_path / "alt" / "lane-a"))
    assert accept(measurement, _binding(tmp_path, owner=moved_root)) == stale_owner

    _claim_lane(tmp_path, env, lane="lane-a", run_id="run-2")
    with pytest.raises(FixtureRefused):
        ScratchOwner.read(second.pid, handle, env=env)


@pytest.mark.skipif(not HAS_PROC_STAT, reason="/proc/self/stat unavailable")
def test_scratch_owner_reads_proc_start_time(
    tmp_path: Path,
    env: dict[str, str],
    spawn_sleeper: Callable[[], subprocess.Popen[bytes]],
) -> None:
    handle = _claim_lane(tmp_path, env, lane="lane-a", run_id="run-1")
    proc = spawn_sleeper()
    owner = ScratchOwner.read(proc.pid, handle, env=env)

    raw = Path(f"/proc/{proc.pid}/stat").read_text(encoding="utf-8")
    expected_started = int(raw.rsplit(")", 1)[1].split()[19])
    assert owner == ScratchOwner(pid=proc.pid, started=expected_started, root=str(handle.root))

    proc.terminate()
    proc.wait(timeout=5)
    with pytest.raises(FileNotFoundError):
        ScratchOwner.read(proc.pid, handle, env=env)


@pytest.mark.skipif(
    not HAS_PROC_STAT or not hasattr(os, "waitid") or not hasattr(os, "WNOWAIT"),
    reason="Linux /proc stat with WNOWAIT unavailable",
)
def test_scratch_owner_rejects_unreaped_zombie_process(
    tmp_path: Path,
    env: dict[str, str],
    spawn_sleeper: Callable[[], subprocess.Popen[bytes]],
) -> None:
    handle = _claim_lane(tmp_path, env, lane="lane-a", run_id="run-1")
    proc = spawn_sleeper()
    owner = ScratchOwner.read(proc.pid, handle, env=env)
    assert owner.pid == proc.pid

    proc.terminate()
    os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
    try:
        stat_text = Path(f"/proc/{proc.pid}/stat").read_text(encoding="utf-8")
        assert stat_text.rsplit(")", 1)[1].split()[0] == "Z"
        with pytest.raises(ProcessLookupError, match="state Z"):
            ScratchOwner.read(proc.pid, handle, env=env)
    finally:
        proc.wait(timeout=5)


def test_parse_proc_stat_handles_comm_with_spaces_and_parens() -> None:
    fields_after_comm = " ".join(["S", *("0" for _ in range(18)), "987654", "1024"])
    assert _parse_proc_stat_started(f"77 (app (worker 1)) {fields_after_comm}\n".encode()) == 987654


@pytest.mark.parametrize("state", ["Z", "X", "x"])
def test_parse_proc_stat_rejects_dead_states(state: str) -> None:
    fields_after_comm = " ".join([state, *("0" for _ in range(18)), "987654", "1024"])
    with pytest.raises(ProcessLookupError, match=f"state {state}"):
        _parse_proc_stat_started(f"77 (app (worker 1)) {fields_after_comm}\n".encode())


def test_matching_dispatched_binding_accepted(tmp_path: Path) -> None:
    binding = _binding(tmp_path, runner="cursor-cloud")
    expected = _binding(tmp_path, runner="cursor-cloud")
    measurement = LaneMeasurement(
        binding,
        (
            Measured(caps.APP_SERVICES, caps.MEASURED, "ok", binding),
            Measured(caps.BROWSER, caps.INAPPLICABLE, "not required", binding),
        ),
    )

    assert accept(measurement, expected) is measurement


def test_reason_redacted_and_capped(tmp_path: Path) -> None:
    binding = _binding(tmp_path)
    secret = "ghp_" + "a1b2c3d4" * 3
    raw = f"probe failed\twith\n  {secret} " + ("x" * (DETAIL_CAP + 40))
    measured = Measured(caps.DATASTORE, caps.UNAVAILABLE, raw, binding)

    assert secret not in measured.reason
    assert "[redacted-token]" in measured.reason
    assert "\n" not in measured.reason and "\t" not in measured.reason
    assert len(measured.reason) <= DETAIL_CAP

    boundary_secret = "ghp_" + "z9y8x7w6" * 3
    boundary = Measured(caps.DATASTORE, caps.UNAVAILABLE, ("a" * (DETAIL_CAP - 5)) + boundary_secret, binding)
    assert boundary_secret not in boundary.reason
    assert len(boundary.reason) <= DETAIL_CAP


def test_measured_and_owner_reject_invalid_values(tmp_path: Path) -> None:
    binding = _binding(tmp_path)
    with pytest.raises(ValueError, match="capability"):
        Measured("unknown capability", caps.MEASURED, "ok", binding)
    with pytest.raises(ValueError, match="status"):
        Measured(caps.APP_SERVICES, caps.UNVERIFIED, "no probe", binding)
    with pytest.raises(ValueError, match="pid"):
        ScratchOwner(pid=0, started=1, root=str(tmp_path / "lane-a"))
    with pytest.raises(ValueError, match="pid"):
        ScratchOwner(pid=True, started=1, root=str(tmp_path / "lane-a"))
    with pytest.raises(ValueError, match="started"):
        ScratchOwner(pid=1, started=-1, root=str(tmp_path / "lane-a"))
    with pytest.raises(ValueError, match="root"):
        ScratchOwner(pid=1, started=1, root="relative/lane-a")
    with pytest.raises(ValueError, match="root"):
        ScratchOwner(pid=1, started=1, root=str(tmp_path) + "/../lane-a")


class _StatusHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://example.invalid/escaped")
        else:
            self.send_response(500 if self.path == "/fail" else 200)
        self.end_headers()
        self.wfile.write(f"body {SECRET} {RAW_QUERY}".encode())

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _StatusHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def _qa_config(profile: str = "none", *, boot: str = "python app.py") -> QaConfig:
    return QaConfig(
        runners=tuple(QaRunner(name, "qa-x") for name in QA_RUNNERS),
        lane=QaLane(boot=boot, base_url="http://127.0.0.1:3000"),
        profile=profile,
        fixtures_load=None,
    )


def _artifact_dir(tmp_path: Path, lane: str = "lane-a") -> Path:
    path = tmp_path / "artifacts" / lane
    path.mkdir(parents=True, exist_ok=True)
    return path


def _same_owner(binding: LaneBinding, target: LaneTarget) -> ScratchOwner:
    return binding.owner


def _no_driver() -> Any:
    raise ModuleNotFoundError("No module named 'playwright'")


def _probes(**overrides: Any) -> LaneProbes:
    return LaneProbes(**{"read_owner": _same_owner, "open_page": _no_driver, **overrides})


def _statuses(measurement: LaneMeasurement) -> dict[str, str]:
    return {item.capability: item.status for item in measurement.measured}


def _reasons(measurement: LaneMeasurement) -> dict[str, str]:
    return {item.capability: item.reason for item in measurement.measured}


def _leftover_probe_files(root: Path) -> list[Path]:
    return list(root.rglob(".qa-artifact-probe-*"))


def test_measure_pipeline_measured_and_inapplicable(tmp_path: Path, env: dict[str, str], server: str) -> None:
    binding = _binding(tmp_path)
    artifacts = _artifact_dir(tmp_path)
    target = LaneTarget(base_url=server + "/", artifact_dir=artifacts, browser=False, env=env)

    measurement = measure(binding, target, _qa_config(), probes=_probes())

    assert [item.capability for item in measurement.measured] == PROBE_ORDER
    assert _statuses(measurement) == {
        caps.APP_SERVICES: caps.MEASURED,
        caps.BROWSER: caps.INAPPLICABLE,
        caps.ARTIFACTS: caps.MEASURED,
        caps.DATASTORE: caps.INAPPLICABLE,
        caps.FIXTURES: caps.INAPPLICABLE,
    }
    assert _reasons(measurement)[caps.APP_SERVICES] == "owner pid 1001 live; http 200"
    assert _reasons(measurement)[caps.ARTIFACTS] == "wrote and read back 32 bytes"
    assert _leftover_probe_files(tmp_path) == []
    manifest = measurement.manifest
    assert manifest is not None and measurement.observations is not None
    assert manifest.complete and manifest.parity
    assert manifest.origin == "dispatched"
    assert manifest.scratch is not None and manifest.scratch.paths == (binding.owner.root, str(artifacts))
    assert {cap.name: cap.status for cap in manifest.capabilities} == _statuses(measurement)
    assert measurement.receipt()["manifest"] == manifest.receipt()
    assert accept(measurement, binding) is measurement

    rehearsal = _binding(tmp_path, origin="rehearsal")
    rehearsed = measure(rehearsal, target, _qa_config(), probes=_probes())
    assert rehearsed.manifest is not None and rehearsed.manifest.origin == "rehearsal"
    assert accept(rehearsed, binding) == Stale(("origin",), "rehearsal receipt is not dispatched proof")

    browser = measure(binding, replace(target, browser=True), _qa_config(), probes=_probes())
    assert _statuses(browser)[caps.BROWSER] == caps.UNAVAILABLE
    assert browser.manifest is not None and not browser.manifest.parity

    handle = _claim_lane(tmp_path, env)
    with_db = measure(binding, replace(target, handle=handle), _qa_config(), probes=_probes())
    assert _statuses(with_db)[caps.DATASTORE] == caps.UNAVAILABLE
    assert _statuses(with_db)[caps.FIXTURES] == caps.UNAVAILABLE
    assert with_db.manifest is not None and not with_db.manifest.parity
    assert with_db.manifest.scratch is not None
    assert str(handle.db) in with_db.manifest.scratch.paths

    no_url = measure(binding, replace(target, base_url=None, browser=True), _qa_config(), probes=_probes())
    assert _statuses(no_url)[caps.APP_SERVICES] == caps.INAPPLICABLE
    assert _statuses(no_url)[caps.BROWSER] == caps.INAPPLICABLE

    other_run = _claim_lane(tmp_path / "other", env, run_id="run-9")
    with pytest.raises(ValueError, match="another lane or run"):
        measure(binding, replace(target, handle=other_run), _qa_config(), probes=_probes())


@pytest.mark.parametrize(
    ("path", "status", "reason"),
    [
        ("/", caps.MEASURED, "owner pid 1001 live; http 200"),
        ("/fail", caps.UNAVAILABLE, "http 500"),
        ("/redirect", caps.UNAVAILABLE, "http 302"),
    ],
)
def test_measure_app_services_reads_loopback_status_without_redirects(
    tmp_path: Path, env: dict[str, str], server: str, path: str, status: str, reason: str
) -> None:
    target = LaneTarget(base_url=server + path, browser=False, env=env)
    measurement = measure(_binding(tmp_path), target, _qa_config(), probes=_probes())
    assert (measurement.measured[0].status, measurement.measured[0].reason) == (status, reason)


@pytest.mark.parametrize(
    "base_url",
    [
        "https://127.0.0.1/",
        "http://example.com/",
        "http://user@127.0.0.1/",
        "http://127.0.0.1:99999/",
        "http://127.0.0.1/\nx",
        "file:///etc/passwd",
    ],
)
def test_measure_app_services_refuses_non_loopback_before_probing(
    tmp_path: Path, env: dict[str, str], base_url: str
) -> None:
    calls: list[object] = []

    def record_owner(binding: LaneBinding, target: LaneTarget) -> ScratchOwner:
        calls.append(target)
        return binding.owner

    def record_get(url: str) -> int:
        calls.append(url)
        return 200

    target = LaneTarget(base_url=base_url, browser=False, env=env)
    measurement = measure(
        _binding(tmp_path), target, _qa_config(), probes=LaneProbes(read_owner=record_owner, http_get=record_get)
    )
    assert _reasons(measurement)[caps.APP_SERVICES] == "base_url must be loopback http"
    assert _statuses(measurement)[caps.APP_SERVICES] == caps.UNAVAILABLE
    assert calls == []


def _raise(exc: BaseException) -> Callable[..., Any]:
    def probe(*args: object) -> Any:
        raise exc

    return probe


@pytest.mark.parametrize(
    ("probes", "reason"),
    [
        (
            {"read_owner": _raise(PermissionError(f"/proc/1/environ {SECRET}"))},
            "scratch owner unavailable (PermissionError)",
        ),
        ({"http_get": _raise(RuntimeError(f"{RAW_QUERY} {SECRET}"))}, "http probe failed (RuntimeError)"),
        ({"http_get": lambda url: True}, "http probe returned invalid status"),
        ({"http_get": lambda url: 700}, "http probe returned invalid status"),
        (
            {"read_owner": lambda binding, target: replace(binding.owner, started=binding.owner.started + 1)},
            "scratch owner changed",
        ),
    ],
)
def test_measure_app_services_unavailable_reports_bounded_reason(
    tmp_path: Path, env: dict[str, str], probes: dict[str, Any], reason: str
) -> None:
    target = LaneTarget(base_url=f"http://127.0.0.1:1/?token={SECRET}", browser=False, env=env)
    measurement = measure(_binding(tmp_path), target, _qa_config(), probes=_probes(**probes))
    assert (measurement.measured[0].status, measurement.measured[0].reason) == (caps.UNAVAILABLE, reason)
    dumped = json.dumps(measurement.receipt())
    assert SECRET not in dumped and RAW_QUERY not in dumped and "127.0.0.1:1" not in dumped


@pytest.mark.skipif(not HAS_PROC_STAT, reason="/proc/self/stat unavailable")
def test_measure_reads_live_owner_from_proc(
    tmp_path: Path, env: dict[str, str], server: str, spawn_sleeper: Callable[[], subprocess.Popen[bytes]]
) -> None:
    proc = spawn_sleeper()
    started = _parse_proc_stat_started(Path(f"/proc/{proc.pid}/stat").read_bytes())
    binding = _binding(tmp_path, owner=_owner(tmp_path, pid=proc.pid, started=started))
    target = LaneTarget(base_url=server + "/", browser=False, env=env)

    live = measure(binding, target, _qa_config())
    assert live.measured[0].status == caps.MEASURED

    proc.terminate()
    proc.wait(timeout=5)
    dead = measure(binding, target, _qa_config())
    assert (dead.measured[0].status, dead.measured[0].reason) == (
        caps.UNAVAILABLE,
        "scratch owner unavailable (FileNotFoundError)",
    )


def _not_lane_scoped(tmp_path: Path, env: dict[str, str]) -> dict[str, Any]:
    return {"artifact_dir": _artifact_dir(tmp_path, "other-lane")}


def _regular_file(tmp_path: Path, env: dict[str, str]) -> dict[str, Any]:
    path = tmp_path / "artifacts" / "lane-a"
    path.parent.mkdir(parents=True)
    path.write_text("not a directory")
    return {"artifact_dir": path}


def _symlink(tmp_path: Path, env: dict[str, str]) -> dict[str, Any]:
    real = _artifact_dir(tmp_path / "elsewhere")
    link = tmp_path / "artifacts" / "lane-a"
    link.parent.mkdir(parents=True)
    link.symlink_to(real, target_is_directory=True)
    return {"artifact_dir": link}


def _inside_owner_root(tmp_path: Path, env: dict[str, str]) -> dict[str, Any]:
    path = tmp_path / "lane-a" / "artifacts"
    path.mkdir(parents=True)
    return {"artifact_dir": path}


def _inside_claimed_lane(tmp_path: Path, env: dict[str, str]) -> dict[str, Any]:
    _claim_lane(tmp_path / "claimed", env, lane="lane-b")
    path = tmp_path / "claimed" / "lane-b" / "lane-a"
    path.mkdir()
    return {"artifact_dir": path}


def _orch_db_overlap(tmp_path: Path, env: dict[str, str]) -> dict[str, Any]:
    path = _artifact_dir(tmp_path)
    return {"artifact_dir": path, "env": {**env, "ORCH_DB": str(path / "orch.db")}}


def _queue_db_overlap(tmp_path: Path, env: dict[str, str]) -> dict[str, Any]:
    path = _artifact_dir(tmp_path)
    return {"artifact_dir": path, "queue_db": path / "queue.db"}


def _read_only(tmp_path: Path, env: dict[str, str]) -> dict[str, Any]:
    path = _artifact_dir(tmp_path)
    path.chmod(0o555)
    return {"artifact_dir": path}


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        (lambda tmp_path, env: {}, "no artifact directory"),
        (_not_lane_scoped, "artifact directory is not an absolute path scoped to the lane"),
        (_regular_file, "artifact probe failed (ENOTDIR)"),
        (_symlink, ("artifact probe failed (ELOOP)", "artifact probe failed (ENOTDIR)")),
        (_inside_owner_root, "artifact directory is inside the lane scratch root"),
        (_inside_claimed_lane, "artifact directory is inside a fixture lane root"),
        (_orch_db_overlap, "artifact directory overlaps production state"),
        (_queue_db_overlap, "artifact directory overlaps production state"),
        pytest.param(
            _read_only,
            "artifact probe failed (EACCES)",
            marks=pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes"),
        ),
    ],
)
def test_measure_artifacts_unavailable(
    tmp_path: Path,
    env: dict[str, str],
    setup: Callable[[Path, dict[str, str]], dict[str, Any]],
    reason: str | tuple[str, ...],
) -> None:
    binding = _binding(tmp_path)
    fields = {"env": env, **setup(tmp_path, env)}
    measurement = measure(binding, LaneTarget(browser=False, **fields), _qa_config(), probes=_probes())

    artifacts = measurement.measured[2]
    assert artifacts.status == caps.UNAVAILABLE
    assert artifacts.reason in (reason if isinstance(reason, tuple) else (reason,))
    assert measurement.manifest is not None and measurement.manifest.scratch is not None
    assert measurement.manifest.scratch.paths == (binding.owner.root,)
    assert _leftover_probe_files(tmp_path) == []


@pytest.mark.parametrize("via", ["env", "queue_db"])
def test_measure_artifacts_refuses_evidence_nested_in_state_dir_without_writing(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    owner = ScratchOwner(pid=1001, started=4200, root=str(tmp_path / "scratch" / "lane-a"))
    binding = _binding(tmp_path, owner=owner)
    db = tmp_path / "state" / "orch.db"
    db.parent.mkdir()
    db.touch()
    evidence = tmp_path / "state" / "evidence" / "lane-a"
    evidence.mkdir(parents=True)
    fields: dict[str, Any] = {"env": {**env, "ORCH_DB": str(db)}} if via == "env" else {"queue_db": db}
    writes: list[int] = []
    real_write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: writes.append(fd) or real_write(fd, data))

    target = LaneTarget(browser=False, artifact_dir=evidence, **{"env": env, **fields})
    measurement = measure(binding, target, _qa_config(), probes=_probes())

    assert writes == []
    assert (measurement.measured[2].status, measurement.measured[2].reason) == (
        caps.UNAVAILABLE,
        "artifact directory overlaps production state",
    )
    assert measurement.manifest is not None and measurement.manifest.scratch is not None
    assert measurement.manifest.scratch.paths == (binding.owner.root,)
    assert list(evidence.iterdir()) == []


def test_measure_redaction_caps_and_manifest_scoping(tmp_path: Path, env: dict[str, str], server: str) -> None:
    binding = _binding(tmp_path)
    target = LaneTarget(base_url=server + "/", artifact_dir=_artifact_dir(tmp_path), browser=True, env=env)
    measurement = measure(
        binding,
        target,
        _qa_config(),
        claims=(
            ClaimRequirement("artifact-evidence", (caps.ARTIFACTS,)),
            ClaimRequirement("fixture-reset", (caps.FIXTURES,)),
        ),
        optional=(caps.BROWSER,),
        probes=_probes(http_get=_raise(ValueError(f"{RAW_QUERY}\n{SECRET}" + "x" * 500))),
    )
    manifest = measurement.manifest
    assert manifest is not None
    assert [item.claim for item in manifest.untestable] == ["fixture-reset"]
    assert [probe.name for probe in manifest.missing_optional] == [caps.BROWSER]
    dumped = json.dumps(measurement.receipt())
    for leaked in (SECRET, RAW_QUERY, server, str(target.artifact_dir)):
        assert leaked not in dumped
    for item in measurement.measured:
        assert "\n" not in item.reason and len(item.reason) <= DETAIL_CAP

    state = tmp_path / "state" / "lane-a"
    aliased = _binding(tmp_path, owner=ScratchOwner(pid=1001, started=4200, root=str(state)))
    with pytest.raises(ValueError, match="production state"):
        measure(
            aliased,
            replace(target, env={**env, "ORCH_DB": str(state / "orch.db")}),
            _qa_config(),
            probes=_probes(),
        )

    other = _binding(tmp_path, runner="cursor-cloud")
    with pytest.raises(ValueError, match="manifest belongs"):
        LaneMeasurement(other, (), manifest=manifest)


def test_measure_enforces_runner_limitations(tmp_path: Path, env: dict[str, str], server: str) -> None:
    binding = _binding(tmp_path, runner="claude-cloud")
    target = LaneTarget(base_url=server + "/", artifact_dir=_artifact_dir(tmp_path), browser=False, env=env)

    measurement = measure(binding, target, _qa_config("full-stack", boot="docker compose up"), probes=_probes())

    assert _statuses(measurement)[caps.APP_SERVICES] == caps.UNAVAILABLE
    assert "docker" in _reasons(measurement)[caps.APP_SERVICES].lower()
    assert _statuses(measurement)[caps.ARTIFACTS] == caps.MEASURED
    manifest = measurement.manifest
    assert manifest is not None and not manifest.parity
    assert {cap.name: cap.status for cap in manifest.capabilities} == _statuses(measurement)


class _Context:
    def __init__(self, unsupported: tuple[str, ...]) -> None:
        self.listeners: dict[str, list[Callable[[Any], None]]] = defaultdict(list)
        self.unsupported = unsupported

    def on(self, event: str, callback: Callable[[Any], None]) -> None:
        if event in self.unsupported:
            raise NotImplementedError(event)
        self.listeners[event].append(callback)

    def remove_listener(self, event: str, callback: Callable[[Any], None]) -> None:
        self.listeners[event].remove(callback)


class _Page:
    def __init__(
        self,
        events: list[tuple[str, Any]],
        *,
        unsupported: tuple[str, ...] = (),
        goto_error: Exception | None = None,
        main: Callable[[str], Any] | None = None,
    ) -> None:
        self.context = _Context(unsupported)
        self.viewport_size = {"width": 1280, "height": 720}
        self.events = events
        self.goto_error = goto_error
        self.main = main
        self.visited: list[str] = []
        self.url = "about:blank"

    def goto(self, url: str) -> Any:
        self.visited.append(url)
        for signal, payload in self.events:
            for callback in list(self.context.listeners[signal]):
                callback(payload)
        if self.goto_error is not None:
            raise self.goto_error
        if self.main is not None:
            response = self.main(url)
        else:
            statuses = [p.status for s, p in self.events if s == "response" and p.request.is_navigation_request()]
            response = _main_document(statuses[0], url) if statuses else None
        if response is not None:
            self.url = response.url
        return response


def _main_document(status: int, url: str, *, redirected_from: str | None = None) -> Any:
    previous = None if redirected_from is None else SimpleNamespace(url=redirected_from, redirected_from=None)
    return SimpleNamespace(status=status, url=url, request=SimpleNamespace(url=url, redirected_from=previous))


def _response(status: int, *, navigation: bool = True, resource_type: str = "document") -> tuple[str, Any]:
    request = SimpleNamespace(
        method="GET",
        resource_type=resource_type,
        url=f"http://127.0.0.1:9/private?token={SECRET}",
        headers={"cookie": SECRET},
        is_navigation_request=lambda: navigation,
    )
    return "response", SimpleNamespace(request=request, status=status, url=request.url, body=lambda: RAW_QUERY.encode())


def _console(level: str = "log") -> tuple[str, Any]:
    return "console", SimpleNamespace(type=level, text=f"{RAW_QUERY} {SECRET}")


def _page_error() -> tuple[str, Any]:
    return "weberror", SimpleNamespace(error=SimpleNamespace(name="TypeError", message=SECRET, stack=RAW_QUERY))


def _opener(page: _Page, opened: list[_Page] | None = None) -> Callable[[], Any]:
    def open_page() -> Any:
        if opened is not None:
            opened.append(page)
        return nullcontext(page)

    return open_page


def _browser_target(tmp_path: Path, env: dict[str, str], server: str) -> LaneTarget:
    return LaneTarget(base_url=server + "/", artifact_dir=_artifact_dir(tmp_path), browser=True, env=env)


def test_measure_browser_end_to_end_with_network_and_console(
    tmp_path: Path, env: dict[str, str], server: str
) -> None:
    binding = _binding(tmp_path)
    target = _browser_target(tmp_path, env, server)
    page = _Page([_response(200), _response(200, navigation=False, resource_type="stylesheet"), _console("warning")])

    measurement = measure(binding, target, _qa_config(), probes=_probes(open_page=_opener(page)))

    assert page.visited == [server + "/"]
    assert _statuses(measurement) == {
        caps.APP_SERVICES: caps.MEASURED,
        caps.BROWSER: caps.MEASURED,
        caps.ARTIFACTS: caps.MEASURED,
        caps.DATASTORE: caps.INAPPLICABLE,
        caps.FIXTURES: caps.INAPPLICABLE,
    }
    assert _reasons(measurement)[caps.BROWSER] == "navigate ok (2 responses, 1 console)"
    assert measurement.observations is not None
    (report,) = measurement.observations.browser
    assert report["action"] == "navigate"
    assert [event["kind"] for event in report["observed"]] == ["navigation", "response", "console"]
    assert report["instrumentation"] == dict.fromkeys(("response", "requestfailed", "console", "weberror"), caps.MEASURED)
    manifest = measurement.manifest
    assert manifest is not None and manifest.complete and manifest.parity
    assert manifest.missing_optional == ()
    assert {probe.name: probe.status for probe in manifest.optional} == {
        f"browser:{signal}": caps.MEASURED for signal in ("response", "requestfailed", "console", "weberror")
    }
    assert {cap.name: cap.status for cap in manifest.capabilities} == _statuses(measurement)


@pytest.mark.parametrize(
    ("events", "reason"),
    [
        ([_response(200)], "navigate ok (1 responses, 0 console)"),
        ([_response(200), _console(), _console("error"), _page_error()], "navigate ok (1 responses, 2 console)"),
    ],
)
def test_measure_browser_quiet_or_noisy_console_is_measured(
    tmp_path: Path, env: dict[str, str], server: str, events: list[tuple[str, Any]], reason: str
) -> None:
    probes = _probes(open_page=_opener(_Page(events)))
    measurement = measure(_binding(tmp_path), _browser_target(tmp_path, env, server), _qa_config(), probes=probes)
    assert (measurement.measured[1].status, measurement.measured[1].reason) == (caps.MEASURED, reason)
    assert measurement.manifest is not None and measurement.manifest.parity


@pytest.mark.parametrize(
    ("unsupported", "status", "reason"),
    [
        (("weberror", "requestfailed"), caps.MEASURED, "navigate ok (1 responses, 1 console)"),
        (("console",), caps.UNAVAILABLE, "browser console listener unavailable"),
        (("response", "console"), caps.UNAVAILABLE, "browser response, console listener unavailable"),
    ],
)
def test_measure_browser_partial_instrumentation_surfaces_missing_optional(
    tmp_path: Path, env: dict[str, str], server: str, unsupported: tuple[str, ...], status: str, reason: str
) -> None:
    page = _Page([_response(200), _console()], unsupported=unsupported)
    measurement = measure(
        _binding(tmp_path), _browser_target(tmp_path, env, server), _qa_config(), probes=_probes(open_page=_opener(page))
    )

    assert (measurement.measured[1].status, measurement.measured[1].reason) == (status, reason)
    manifest = measurement.manifest
    assert manifest is not None
    missing = {f"browser:{signal}": caps.UNAVAILABLE for signal in unsupported}
    assert {probe.name: probe.status for probe in manifest.missing_optional} == missing
    assert manifest.receipt()["missing_optional"] == missing
    assert manifest.parity is (status == caps.MEASURED)


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        (_Page([]), "browser navigate returned no main document"),
        (
            _Page([_response(204, navigation=False, resource_type="fetch")]),
            "browser navigate returned no main document",
        ),
        (_Page([_response(500), _console()]), "browser main document was not 2xx"),
        (
            _Page([_response(500), _response(200, navigation=False, resource_type="image")]),
            "browser main document was not 2xx",
        ),
        (_Page([_response(200)], goto_error=TimeoutError(SECRET)), "browser probe failed (TimeoutError)"),
    ],
)
def test_measure_browser_unavailable_keeps_sanitized_report(
    tmp_path: Path, env: dict[str, str], server: str, page: _Page, reason: str
) -> None:
    measurement = measure(
        _binding(tmp_path), _browser_target(tmp_path, env, server), _qa_config(), probes=_probes(open_page=_opener(page))
    )

    assert (measurement.measured[1].status, measurement.measured[1].reason) == (caps.UNAVAILABLE, reason)
    assert measurement.observations is not None and len(measurement.observations.browser) == 1
    assert measurement.manifest is not None and not measurement.manifest.parity


OFF_LANE = "https://example.invalid/sign-in"


@pytest.mark.parametrize(
    ("events", "main", "reason"),
    [
        (
            [_response(503), _response(200)],
            lambda url: _main_document(503, url),
            "browser main document was not 2xx",
        ),
        (
            [_response(302), _response(200)],
            lambda url: _main_document(200, OFF_LANE, redirected_from=url),
            "browser navigate left the lane origin",
        ),
        (
            [_response(302), _response(200)],
            lambda url: _main_document(200, url, redirected_from=OFF_LANE),
            "browser navigate left the lane origin",
        ),
        (
            [_response(200)],
            lambda url: _main_document(200, url.replace("127.0.0.1", "localhost")),
            "browser navigate left the lane origin",
        ),
    ],
)
def test_measure_browser_proof_comes_from_the_lane_main_document(
    tmp_path: Path,
    env: dict[str, str],
    server: str,
    events: list[tuple[str, Any]],
    main: Callable[[str], Any],
    reason: str,
) -> None:
    page = _Page(events, main=main)
    measurement = measure(
        _binding(tmp_path), _browser_target(tmp_path, env, server), _qa_config(), probes=_probes(open_page=_opener(page))
    )

    assert (measurement.measured[1].status, measurement.measured[1].reason) == (caps.UNAVAILABLE, reason)
    assert measurement.manifest is not None and not measurement.manifest.parity
    assert measurement.observations is not None
    (report,) = measurement.observations.browser
    assert [event["kind"] for event in report["observed"]] == ["navigation"] * len(events)
    assert "example.invalid" not in json.dumps([measurement.receipt(), report])


@pytest.mark.parametrize(
    ("open_page", "reason"),
    [
        (_no_driver, "no browser driver (ModuleNotFoundError)"),
        (_raise(RuntimeError(f"chromium missing {SECRET}")), "browser probe failed (RuntimeError)"),
        (lambda: object(), "browser probe failed (TypeError)"),
    ],
)
def test_measure_browser_without_driver_is_unavailable(
    tmp_path: Path, env: dict[str, str], server: str, open_page: Callable[[], Any], reason: str
) -> None:
    measurement = measure(
        _binding(tmp_path), _browser_target(tmp_path, env, server), _qa_config(), probes=_probes(open_page=open_page)
    )

    assert (measurement.measured[1].status, measurement.measured[1].reason) == (caps.UNAVAILABLE, reason)
    assert measurement.observations is not None and measurement.observations.browser == ()
    assert measurement.manifest is not None and not measurement.manifest.parity
    assert SECRET not in json.dumps(measurement.receipt())


def test_lane_probes_require_callable_open_page() -> None:
    with pytest.raises(ValueError, match="callable"):
        LaneProbes(open_page="chromium")


@pytest.mark.parametrize(
    "base_url",
    [
        "http://example.com/",
        "https://127.0.0.1/",
        f"http://user:{SECRET}@127.0.0.1/",
        "http://127.0.0.1/\nx",
        "http://127.0.0.1:0/",
        "file:///etc/passwd",
    ],
)
def test_measure_browser_refuses_non_loopback_before_opening_page(
    tmp_path: Path, env: dict[str, str], base_url: str
) -> None:
    opened: list[_Page] = []
    probes = _probes(open_page=_opener(_Page([_response(200)]), opened))
    target = LaneTarget(base_url=base_url, browser=True, env=env)

    measurement = measure(_binding(tmp_path), target, _qa_config(), probes=probes)

    assert (measurement.measured[1].status, measurement.measured[1].reason) == (
        caps.UNAVAILABLE,
        "base_url must be loopback http",
    )
    assert opened == []
    assert measurement.observations is not None and measurement.observations.browser == ()


def test_measure_browser_redacts_sensitive_payloads_and_errors(
    tmp_path: Path, env: dict[str, str], server: str
) -> None:
    page = _Page(
        [_response(200), _console("error"), _page_error()],
        goto_error=RuntimeError(f"{RAW_QUERY}\n{SECRET} {server}/private"),
    )
    target = replace(_browser_target(tmp_path, env, server), base_url=f"{server}/?token={SECRET}")
    measurement = measure(_binding(tmp_path), target, _qa_config(), probes=_probes(open_page=_opener(page)))

    assert measurement.measured[1].reason == "browser probe failed (RuntimeError)"
    assert measurement.observations is not None and measurement.manifest is not None
    dumped = json.dumps(
        [measurement.receipt(), measurement.manifest.receipt(), measurement.observations.browser]
    )
    for leaked in (SECRET, RAW_QUERY, server, "private", "cookie"):
        assert leaked not in dumped
    for item in measurement.measured:
        assert "\n" not in item.reason and len(item.reason) <= DETAIL_CAP


def _fake_playwright(monkeypatch: pytest.MonkeyPatch, calls: list[object]) -> _Page:
    page = _Page([_response(200), _console()])
    page.set_default_timeout = lambda ms: calls.append(("timeout", ms))
    context = SimpleNamespace(new_page=lambda: page, close=lambda: calls.append("context.close"))
    browser = SimpleNamespace(new_context=lambda: context, close=lambda: calls.append("browser.close"))

    def launch(**kwargs: object) -> Any:
        calls.append(("launch", kwargs))
        return browser

    module = ModuleType("playwright.sync_api")
    module.sync_playwright = lambda: nullcontext(SimpleNamespace(chromium=SimpleNamespace(launch=launch)))
    monkeypatch.setitem(sys.modules, "playwright", ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
    return page


def test_default_open_page_launches_headless_chromium_and_cleans_up(
    tmp_path: Path, env: dict[str, str], server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []
    page = _fake_playwright(monkeypatch, calls)
    probes = LaneProbes(read_owner=_same_owner)

    measurement = measure(_binding(tmp_path), _browser_target(tmp_path, env, server), _qa_config(), probes=probes)

    assert measurement.measured[1].status == caps.MEASURED
    assert calls == [("launch", {"headless": True}), ("timeout", 10_000), "context.close", "browser.close"]

    calls.clear()
    page.goto_error = TimeoutError("navigation timed out")
    failed = measure(_binding(tmp_path), _browser_target(tmp_path, env, server), _qa_config(), probes=probes)
    assert failed.measured[1].reason == "browser probe failed (TimeoutError)"
    assert calls[-2:] == ["context.close", "browser.close"]


def test_default_open_page_without_playwright_is_unavailable(
    tmp_path: Path, env: dict[str, str], server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "playwright", None)
    measurement = measure(
        _binding(tmp_path),
        _browser_target(tmp_path, env, server),
        _qa_config(),
        probes=LaneProbes(read_owner=_same_owner),
    )
    assert (measurement.measured[1].status, measurement.measured[1].reason) == (
        caps.UNAVAILABLE,
        "no browser driver (ModuleNotFoundError)",
    )


def _fixture_lane(
    tmp_path: Path, env: dict[str, str], *, table: str = "items", value: str = "seed"
) -> tuple[LaneHandle, dict[str, qa_fixture_db.TableStat]]:
    handle = _claim_lane(tmp_path, env)
    with sqlite3.connect(handle.db) as conn:
        conn.execute(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY, value TEXT)')
        conn.executemany(f'INSERT INTO "{table}" (value) VALUES (?)', [(value,), ("other",)])
    conn.close()
    qa_fixture_db.snapshot(handle, env=env)
    return handle, qa_fixture_db.aggregate(handle, env=env)


def _fixture_target(handle: LaneHandle, baseline: Any, env: dict[str, str]) -> LaneTarget:
    return LaneTarget(handle=handle, baseline=baseline, browser=False, env=env)


def _no_op(handle: LaneHandle, env: Any) -> None:
    pass


def _raise_query(handle: LaneHandle, env: Any) -> None:
    raise sqlite3.OperationalError(f"{RAW_QUERY} {SECRET}")


def test_measure_fixture_isolation_and_reset_measured(tmp_path: Path, env: dict[str, str]) -> None:
    handle, baseline = _fixture_lane(tmp_path, env)
    binding = _binding(tmp_path)

    measurement = measure(binding, _fixture_target(handle, baseline, env), _qa_config(profile="none"), probes=_probes())

    assert _statuses(measurement)[caps.DATASTORE] == caps.MEASURED
    assert _statuses(measurement)[caps.FIXTURES] == caps.MEASURED
    assert _reasons(measurement)[caps.DATASTORE] == "1 tables match claim baseline"
    assert _reasons(measurement)[caps.FIXTURES] == "reset restored 1 tables to claim baseline"
    assert measurement.observations is not None
    data = measurement.observations.data
    assert len(data) == 2
    for record in data:
        qa_fixture_db.check_record(record)
        assert (record["lane"], record["run_id"]) == ("lane-a", "run-1")
    assert data[0]["tables"] == {"items": {"before_rows": 2, "after_rows": 2, "changed": False}}
    assert qa_fixture_db.aggregate(handle, env=env) == baseline
    assert "qa_reset_probe" not in qa_fixture_db.tables(handle, env=env)
    manifest = measurement.manifest
    assert manifest is not None and manifest.scratch is not None
    assert {str(handle.root), str(handle.db)} <= set(manifest.scratch.paths)
    assert {cap.name: cap.status for cap in manifest.capabilities} == _statuses(measurement)
    assert accept(measurement, binding) is measurement


def test_measure_fixture_stale_row_fails_isolation_before_reset(tmp_path: Path, env: dict[str, str]) -> None:
    handle, baseline = _fixture_lane(tmp_path, env)
    with sqlite3.connect(handle.db) as conn:
        conn.execute("INSERT INTO items (value) VALUES ('stale')")
    conn.close()

    measurement = measure(
        _binding(tmp_path), _fixture_target(handle, baseline, env), _qa_config(), probes=_probes()
    )

    assert _statuses(measurement)[caps.DATASTORE] == caps.UNAVAILABLE
    assert _reasons(measurement)[caps.DATASTORE] == "stale rows in 1 tables"
    assert _statuses(measurement)[caps.FIXTURES] == caps.MEASURED
    assert qa_fixture_db.aggregate(handle, env=env) == baseline


@pytest.mark.parametrize("via", ["queue_db", "env"])
def test_measure_refuses_production_fixture_before_mutation(tmp_path: Path, env: dict[str, str], via: str) -> None:
    handle, baseline = _fixture_lane(tmp_path, env)
    with sqlite3.connect(handle.db) as conn:
        conn.execute("INSERT INTO items (value) VALUES ('post-snapshot')")
    conn.close()
    target = _fixture_target(handle, baseline, env)
    if via == "queue_db":
        target = replace(target, queue_db=handle.db)
    else:
        target = replace(target, env={**env, "ORCH_DB": str(handle.db)})

    with pytest.raises(ValueError, match="overlaps production state"):
        measure(_binding(tmp_path), target, _qa_config(), probes=_probes())

    with sqlite3.connect(handle.db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM items").fetchone() == (3,)
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'qa_reset_probe'").fetchall() == []
    conn.close()


def test_measure_fixture_evidence_follows_runner_limitation(tmp_path: Path, env: dict[str, str]) -> None:
    handle, baseline = _fixture_lane(tmp_path, env)
    binding = _binding(tmp_path, runner="claude-cloud")
    qa = _qa_config("full-stack", boot="docker compose up")

    measurement = measure(binding, _fixture_target(handle, baseline, env), qa, probes=_probes())

    assert _statuses(measurement)[caps.DATASTORE] == caps.UNAVAILABLE
    assert _statuses(measurement)[caps.FIXTURES] == caps.MEASURED
    assert measurement.observations is not None and len(measurement.observations.data) == 1


@pytest.mark.parametrize(
    ("case", "datastore", "fixtures", "records"),
    [
        ("no-baseline", (caps.UNAVAILABLE, "no claim-time baseline"), (caps.UNAVAILABLE, "no claim-time baseline"), 0),
        (
            "reclaimed",
            (caps.UNAVAILABLE, "fixture isolation refused (FixtureRefused)"),
            (caps.UNAVAILABLE, "fixture isolation refused (FixtureRefused)"),
            0,
        ),
        (
            "foreign-owner",
            (caps.UNAVAILABLE, "fixture root is not the scratch owner's root"),
            (caps.UNAVAILABLE, "fixture root is not the scratch owner's root"),
            0,
        ),
        ("no-op-mutate", (caps.MEASURED, "1 tables match claim baseline"), (caps.UNAVAILABLE, "probe mutation changed nothing"), 1),
        ("no-op-restore", (caps.MEASURED, "1 tables match claim baseline"), (caps.UNAVAILABLE, "reset left 1 tables changed"), 2),
        (
            "raising-restore",
            (caps.MEASURED, "1 tables match claim baseline"),
            (caps.UNAVAILABLE, "fixture reset failed (OperationalError)"),
            1,
        ),
        ("bad-table-name", (caps.UNAVAILABLE, "fixture evidence refused"), (caps.UNAVAILABLE, "fixture evidence refused"), 0),
    ],
)
def test_measure_fixture_unavailable(
    tmp_path: Path,
    env: dict[str, str],
    case: str,
    datastore: tuple[str, str],
    fixtures: tuple[str, str],
    records: int,
) -> None:
    handle, baseline = _fixture_lane(tmp_path, env, table="bad-name" if case == "bad-table-name" else "items")
    binding = _binding(tmp_path)
    target = _fixture_target(handle, baseline, env)
    probes = _probes()
    if case == "no-baseline":
        target = replace(target, baseline=None)
    elif case == "reclaimed":
        claim(handle.root, "run/orch.db", lane="lane-a", run_id="run-2", env=env)
    elif case == "foreign-owner":
        other = tmp_path / "other" / "lane-a"
        other.mkdir(parents=True)
        binding = _binding(tmp_path, owner=ScratchOwner(pid=1001, started=4200, root=str(other)))
    elif case == "no-op-mutate":
        probes = _probes(mutate=_no_op)
    elif case == "no-op-restore":
        probes = _probes(restore=_no_op)
    elif case == "raising-restore":
        probes = _probes(restore=_raise_query)

    measurement = measure(binding, target, _qa_config(), probes=probes)

    statuses, reasons = _statuses(measurement), _reasons(measurement)
    assert (statuses[caps.DATASTORE], reasons[caps.DATASTORE]) == datastore
    assert (statuses[caps.FIXTURES], reasons[caps.FIXTURES]) == fixtures
    assert measurement.observations is not None
    assert len(measurement.observations.data) == records


def test_measure_fixture_receipt_counts_only(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    nonce = "n0nce" * 6
    monkeypatch.setattr(secrets, "token_hex", lambda nbytes=None: nonce)
    handle, baseline = _fixture_lane(tmp_path, env, value=SECRET)

    measurement = measure(
        _binding(tmp_path), _fixture_target(handle, baseline, env), _qa_config(), probes=_probes(restore=_raise_query)
    )

    assert measurement.manifest is not None and measurement.observations is not None
    dumped = json.dumps([measurement.receipt(), measurement.manifest.receipt(), measurement.observations.data])
    banned = [SECRET, RAW_QUERY, nonce, "SELECT", "INSERT", "CREATE", *(stat.digest for stat in baseline.values())]
    assert [word for word in banned if word in dumped] == []
    assert all(len(item.reason) <= DETAIL_CAP and "\n" not in item.reason for item in measurement.measured)


def test_lane_probes_and_target_validate_fixture_fields(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="callable"):
        LaneProbes(mutate="insert")
    with pytest.raises(ValueError, match="callable"):
        LaneProbes(restore="backup")
    with pytest.raises(ValueError, match="baseline"):
        LaneTarget(baseline={"items": (2, "digest")})


@pytest.fixture
def dashboard_lane(tmp_path: Path, env: dict[str, str]) -> Iterator[SimpleNamespace]:
    if not HAS_PROC_STAT:
        pytest.skip("/proc/self/stat unavailable")
    lane = tmp_path / "lane-a"
    proc = boot(tmp_path, QA_LANE_DIR=str(lane))
    try:
        url = ready_url(proc)
        handle = claim(lane / "run", "orch.db", lane="lane-a", run_id="run-1", env=env)
        qa_fixture_db.snapshot(handle, env=env)
        baseline = qa_fixture_db.aggregate(handle, env=env)
        binding = _binding(tmp_path, owner=ScratchOwner.read(proc.pid, handle, env=env))
        artifacts = lane / "artifacts"
        artifacts.mkdir()
        target = LaneTarget(
            base_url=url, handle=handle, artifact_dir=artifacts, browser=True, env=env, baseline=baseline
        )
        yield SimpleNamespace(
            url=url, handle=handle, baseline=baseline, binding=binding, target=target, artifacts=artifacts
        )
    finally:
        proc.terminate()
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=5)
        assert proc.poll() is not None


def _lane_page(url: str) -> _Page:
    def fetch(target: str) -> Any:
        with urllib.request.urlopen(target, timeout=5) as response:
            return _main_document(response.status, target)

    return _Page([_response(200), _console()], main=fetch)


def _lane_probes(lane: SimpleNamespace, **overrides: Any) -> LaneProbes:
    return LaneProbes(**{"open_page": _opener(_lane_page(lane.url)), **overrides})


def _drift_row(handle: LaneHandle) -> None:
    with sqlite3.connect(handle.db) as conn:
        conn.execute("UPDATE feeder_items SET title = 'drift' WHERE rowid = (SELECT MIN(rowid) FROM feeder_items)")
    conn.close()


def test_local_lane_measures_each_capability(dashboard_lane: SimpleNamespace, env: dict[str, str]) -> None:
    lane = dashboard_lane
    binding, target, handle = lane.binding, lane.target, lane.handle
    qa = _qa_config(profile="none")

    measurement = measure(binding, target, qa, probes=_lane_probes(lane))

    tables = len(lane.baseline)
    assert [item.capability for item in measurement.measured] == PROBE_ORDER
    assert _statuses(measurement) == dict.fromkeys(PROBE_ORDER, caps.MEASURED)
    assert _reasons(measurement) == {
        caps.APP_SERVICES: f"owner pid {binding.owner.pid} live; http 200",
        caps.BROWSER: "navigate ok (1 responses, 1 console)",
        caps.ARTIFACTS: "wrote and read back 32 bytes",
        caps.DATASTORE: f"{tables} tables match claim baseline",
        caps.FIXTURES: f"reset restored {tables} tables to claim baseline",
    }
    manifest = measurement.manifest
    assert manifest is not None and manifest.complete and manifest.parity and manifest.origin == "dispatched"
    assert manifest.scratch is not None
    assert {str(handle.root), str(handle.db), str(lane.artifacts)} <= set(manifest.scratch.paths)
    assert accept(measurement, binding) is measurement

    pre_launch = replace(binding, owner=replace(binding.owner, started=binding.owner.started - 1))
    stale = measure(pre_launch, target, qa, probes=_lane_probes(lane))
    assert (_statuses(stale)[caps.APP_SERVICES], _reasons(stale)[caps.APP_SERVICES]) == (
        caps.UNAVAILABLE,
        "scratch owner changed",
    )
    verdict = accept(stale, binding)
    assert isinstance(verdict, Stale) and verdict.fields == ("owner",)

    for change, inapplicable in [
        ({"browser": False}, {caps.BROWSER}),
        ({"base_url": None}, {caps.APP_SERVICES, caps.BROWSER}),
        ({"handle": None}, {caps.DATASTORE, caps.FIXTURES}),
    ]:
        statuses = _statuses(measure(binding, replace(target, **change), qa, probes=_lane_probes(lane)))
        assert {name for name, status in statuses.items() if status == caps.INAPPLICABLE} == inapplicable
        assert {name for name, status in statuses.items() if status != caps.INAPPLICABLE} == set(
            PROBE_ORDER
        ) - inapplicable

    _drift_row(handle)
    drifted = measure(binding, target, qa, probes=_lane_probes(lane))
    assert (_statuses(drifted)[caps.DATASTORE], _reasons(drifted)[caps.DATASTORE]) == (
        caps.UNAVAILABLE,
        "stale rows in 1 tables",
    )
    assert _statuses(drifted)[caps.FIXTURES] == caps.MEASURED

    assert qa_fixture_db.aggregate(handle, env=env) == lane.baseline
    assert "qa_reset_probe" not in qa_fixture_db.tables(handle, env=env)
    assert _leftover_probe_files(lane.artifacts) == []


EXPLORE = qa_exploration.config({"minutes": 2, "actions": 4, "fixtures": ["long-list"]})
SCENARIOS = (LaneScenario("qa-1", "ac-3", ("Open the ticket list.",), "Tickets appear", "dashboard", ()),)
EXPLORATION_QA = replace(_qa_config(profile="none"), fixtures_load="make seed")


def test_gate_exploration_offers_on_healthy_lane(dashboard_lane: SimpleNamespace) -> None:
    lane = dashboard_lane
    measurement = measure(lane.binding, lane.target, EXPLORATION_QA, probes=_lane_probes(lane))
    assert _statuses(measurement) == dict.fromkeys(PROBE_ORDER, caps.MEASURED)

    result = gate_exploration(measurement, lane.binding, EXPLORE, SCENARIOS, EXPLORATION_QA, kind="head")

    assert isinstance(result, qa_exploration.Offer)
    assert result.reset == EXPLORATION_QA.fixtures_load
    assert result.charters[0].environment == lane.binding.lane


@pytest.mark.parametrize(
    "fault",
    [
        pytest.param(caps.DATASTORE, id="stale-rows"),
        pytest.param(caps.FIXTURES, id="ineffective-reset"),
        pytest.param(caps.BROWSER, id="missing-browser"),
        pytest.param(
            caps.ARTIFACTS,
            id="unwritable-artifacts",
            marks=pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes"),
        ),
    ],
)
def test_gate_exploration_refuses_single_fault(dashboard_lane: SimpleNamespace, fault: str) -> None:
    lane = dashboard_lane
    probes = _lane_probes(lane)
    if fault == caps.DATASTORE:
        _drift_row(lane.handle)
    elif fault == caps.FIXTURES:
        probes = replace(probes, restore=_no_op)
    elif fault == caps.BROWSER:
        probes = replace(probes, open_page=_no_driver)
    elif fault == caps.ARTIFACTS:
        lane.artifacts.chmod(0o555)

    measurement = measure(lane.binding, lane.target, EXPLORATION_QA, optional=(fault,), probes=probes)
    expected = dict.fromkeys(PROBE_ORDER, caps.MEASURED)
    expected[fault] = caps.UNAVAILABLE
    assert _statuses(measurement) == expected
    assert measurement.manifest is not None and measurement.manifest.parity
    receipt = measurement.receipt()

    result = gate_exploration(measurement, lane.binding, EXPLORE, SCENARIOS, EXPLORATION_QA, kind="head")

    assert result == qa_exploration.Unavailable(f"{fault} unavailable: {_reasons(measurement)[fault]}")
    assert measurement.receipt() == receipt
    assert receipt["capabilities"][fault]["status"] == caps.UNAVAILABLE
    assert {cap.name: cap.status for cap in measurement.manifest.capabilities} == expected


def test_gate_exploration_config_flag_cannot_create_measurement(dashboard_lane: SimpleNamespace) -> None:
    lane = dashboard_lane
    binding = lane.binding
    target = replace(lane.target, handle=None, browser=True)
    qa = EXPLORATION_QA
    missing = measure(binding, target, qa, probes=_lane_probes(lane, open_page=_no_driver))
    assert _statuses(missing)[caps.BROWSER] == caps.UNAVAILABLE
    assert _statuses(missing)[caps.FIXTURES] == caps.INAPPLICABLE
    refused = gate_exploration(missing, binding, EXPLORE, SCENARIOS, qa, kind="head")
    assert isinstance(refused, qa_exploration.Unavailable) and caps.BROWSER in refused.reason

    measurement = measure(binding, target, qa, probes=_lane_probes(lane))
    assert gate_exploration(measurement, binding, EXPLORE, SCENARIOS, qa, kind="head") == (
        qa_exploration.Unavailable("fixture reset is not measured")
    )
    claimed = tuple(caps.Capability(name, caps.MEASURED) for name in PROBE_ORDER)
    forged = build_manifest(
        probe_job_for(binding.runner, qa, binding.lane, binding.run_id, browser=True),
        Observations(claimed, (), (), True, ()),
        (),
        origin=binding.origin,
    )
    for manifest in (forged, None):
        swapped = replace(measurement, manifest=manifest)
        assert gate_exploration(swapped, binding, EXPLORE, SCENARIOS, qa, kind="head") == (
            qa_exploration.Unavailable("manifest does not match the lane measurement")
        )


def test_gate_exploration_checks_binding_and_attempt(dashboard_lane: SimpleNamespace) -> None:
    lane = dashboard_lane
    binding = lane.binding
    qa = EXPLORATION_QA
    target = replace(lane.target, browser=False)
    measurement = measure(binding, target, qa, probes=_lane_probes(lane))
    assert _statuses(measurement)[caps.BROWSER] == caps.INAPPLICABLE
    result = gate_exploration(measurement, binding, EXPLORE, SCENARIOS, qa, kind="head")
    assert isinstance(result, qa_exploration.Offer)
    assert gate_exploration(measurement, binding, EXPLORE, SCENARIOS, qa, kind="base") == (
        qa_exploration.Unavailable("base lanes do not explore")
    )

    changed = replace(binding, owner=replace(binding.owner, started=binding.owner.started + 1))
    assert gate_exploration(measurement, changed, EXPLORE, SCENARIOS, qa, kind="head") == (
        qa_exploration.Unavailable("stale lane measurement (owner)")
    )
    assert gate_exploration(measurement, changed, None, SCENARIOS, qa, kind="head") == (
        qa_exploration.Unavailable("not requested")
    )
    retry = replace(binding, attempt=2)
    replacement = measure(retry, target, qa, probes=_lane_probes(lane))
    assert gate_exploration(replacement, retry, EXPLORE, SCENARIOS, qa, kind="head") == (
        qa_exploration.Unavailable("replacement lane does not repeat exploration")
    )


def test_local_lane_real_playwright_browser(dashboard_lane: SimpleNamespace) -> None:
    pytest.importorskip("playwright")
    lane = dashboard_lane

    measurement = measure(lane.binding, lane.target, _qa_config(profile="none"))

    assert _statuses(measurement)[caps.BROWSER] == caps.MEASURED, _reasons(measurement)[caps.BROWSER]
    assert measurement.observations is not None
    (report,) = measurement.observations.browser
    assert any(event["kind"] == "navigation" for event in report["observed"])
    assert report["instrumentation"]["response"] == caps.MEASURED
    assert report["instrumentation"]["console"] == caps.MEASURED


def _leak_title(handle: LaneHandle, env: Any) -> None:
    with qa_fixture_db.open_readwrite(handle, env=env) as conn:
        conn.execute("UPDATE feeder_items SET title = ?", (f"{RAW_QUERY} {SECRET}",))
        conn.commit()


def test_receipt_omits_rows_and_queries(dashboard_lane: SimpleNamespace, env: dict[str, str]) -> None:
    lane = dashboard_lane
    with qa_fixture_db.open_readonly(lane.handle, env=env) as conn:
        titles = [title for (title,) in conn.execute("SELECT title FROM feeder_items") if title]
    assert titles

    measurement = measure(
        lane.binding, lane.target, _qa_config(profile="none"), probes=_lane_probes(lane, mutate=_leak_title)
    )

    assert _statuses(measurement)[caps.FIXTURES] == caps.MEASURED
    observations, manifest = measurement.observations, measurement.manifest
    assert observations is not None and manifest is not None
    for record in observations.data:
        qa_fixture_db.check_record(record)
    dumped = json.dumps(
        [measurement.receipt(), manifest.receipt(), observations.data, observations.browser]
    )
    digests = [stat.digest for stat in lane.baseline.values()]
    banned = [*titles, SECRET, RAW_QUERY, "SELECT", "UPDATE", "INSERT", "CREATE", *digests]
    assert [word for word in banned if word in dumped] == []
    assert all(len(item.reason) <= DETAIL_CAP and "\n" not in item.reason for item in measurement.measured)


def test_measure_binds_loopback_origin_and_validates_measurement(
    dashboard_lane: SimpleNamespace, tmp_path: Path
) -> None:
    lane = dashboard_lane
    qa = _qa_config(profile="none")
    expected_origin = lane.target.base_url.rstrip("/")

    measured = measure(lane.binding, lane.target, qa, probes=_lane_probes(lane))
    assert measured.measured_origin == expected_origin
    assert "measured_origin" not in measured.receipt()

    no_url = measure(lane.binding, replace(lane.target, base_url=None), qa, probes=_lane_probes(lane))
    assert _statuses(no_url)[caps.APP_SERVICES] == caps.INAPPLICABLE
    assert no_url.measured_origin is None

    failing = measure(lane.binding, lane.target, qa, probes=_lane_probes(lane, http_get=lambda _url: 503))
    assert _statuses(failing)[caps.APP_SERVICES] == caps.UNAVAILABLE
    assert failing.measured_origin is None

    limited = measure(
        replace(lane.binding, runner="claude-cloud"),
        lane.target,
        _qa_config("full-stack", boot="docker compose up"),
        probes=_lane_probes(lane),
    )
    assert _statuses(limited)[caps.APP_SERVICES] == caps.UNAVAILABLE
    assert limited.measured_origin is None

    ipv6 = measure(
        lane.binding,
        replace(lane.target, base_url="http://[::1]:8080/health", browser=False),
        qa,
        probes=_lane_probes(lane, http_get=lambda _url: 200),
    )
    assert ipv6.measured_origin == "http://[::1]:8080"

    binding = _binding(tmp_path)
    app_ok = Measured(caps.APP_SERVICES, caps.MEASURED, "http 200", binding)
    app_na = Measured(caps.APP_SERVICES, caps.INAPPLICABLE, "no base_url", binding)
    with pytest.raises(ValueError, match="measured app services"):
        LaneMeasurement(binding, (app_na,), measured_origin="http://127.0.0.1:8080")
    for bad in ("http://example.com:80", "https://127.0.0.1:8080", "http://127.0.0.1:8080/", "http://127.0.0.1:0"):
        with pytest.raises(ValueError, match="canonical loopback http origin"):
            LaneMeasurement(binding, (app_ok,), measured_origin=bad)


def test_measure_binds_immutable_baseline_and_validates_measurement(
    dashboard_lane: SimpleNamespace, tmp_path: Path
) -> None:
    lane = dashboard_lane
    qa = _qa_config(profile="none")
    mutable_baseline = dict(lane.baseline)

    measured = measure(lane.binding, replace(lane.target, baseline=mutable_baseline), qa, probes=_lane_probes(lane))
    assert isinstance(measured.measured_baseline, MappingProxyType)
    assert measured.measured_baseline == lane.baseline
    assert "measured_baseline" not in measured.receipt()
    mutable_baseline.clear()
    assert measured.measured_baseline == lane.baseline
    with pytest.raises(TypeError):
        measured.measured_baseline["feeder_items"] = TableStat(0, "0" * 64)  # type: ignore[index]

    no_handle = measure(lane.binding, replace(lane.target, handle=None, baseline=None), qa, probes=_lane_probes(lane))
    assert _statuses(no_handle)[caps.FIXTURES] == caps.INAPPLICABLE
    assert no_handle.measured_baseline is None

    no_baseline = measure(lane.binding, replace(lane.target, baseline=None), qa, probes=_lane_probes(lane))
    assert _statuses(no_baseline)[caps.FIXTURES] == caps.UNAVAILABLE
    assert no_baseline.measured_baseline is None

    no_restore = measure(lane.binding, lane.target, qa, probes=_lane_probes(lane, restore=lambda _h, _e: None))
    assert _statuses(no_restore)[caps.FIXTURES] == caps.UNAVAILABLE
    assert no_restore.measured_baseline is None

    binding = _binding(tmp_path)
    fix_ok = Measured(caps.FIXTURES, caps.MEASURED, "reset ok", binding)
    fix_na = Measured(caps.FIXTURES, caps.INAPPLICABLE, "no handle", binding)
    raw = {"tickets": TableStat(2, "a" * 64)}
    direct = LaneMeasurement(binding, (fix_ok,), measured_baseline=raw)
    assert isinstance(direct.measured_baseline, MappingProxyType)
    raw["tickets"] = TableStat(2, "b" * 64)
    assert direct.measured_baseline == {"tickets": TableStat(2, "a" * 64)}
    with pytest.raises(ValueError, match="measured fixtures"):
        LaneMeasurement(binding, (fix_na,), measured_baseline=raw)
    for bad in ("not-a-mapping", {1: TableStat(1, "a")}, {"tickets": ("1", "a")}):
        with pytest.raises(ValueError, match="measured_baseline"):
            LaneMeasurement(binding, (fix_ok,), measured_baseline=bad)  # type: ignore[arg-type]
