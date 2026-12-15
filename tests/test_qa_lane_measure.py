from __future__ import annotations

import os
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from lib import qa_capabilities as caps
from lib.qa_env_manifest import ManifestOrigin
from lib.qa_fixture_db import FixtureRefused, LaneHandle, claim
from lib.qa_lane_measure import (
    LaneBinding,
    LaneMeasurement,
    Measured,
    ScratchOwner,
    Stale,
    _parse_proc_stat_started,
    accept,
)
from lib.qa_observations import DETAIL_CAP

REV_A = "a" * 40
REV_B = "b" * 40
HAS_PROC_STAT = Path("/proc/self/stat").is_file()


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
