from __future__ import annotations

import contextlib
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import disk_wake, health, queue
from lib.device_monitor import DeviceMonitor
from lib.queue import SQLiteJobQueue
from tests.test_account_doctor import poll_errors, poller
from tests.test_dispatcher import RaisingGrokDelivery

REPO = "Owner/Factory"
GIB = 2**30
LIMIT = 300 * GIB
OVER = 312 * GIB
DAY = 24 * 60 * 60
MORNING = datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc).timestamp()
EVENING = datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc).timestamp()
NEXT_DAY = datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc).timestamp()
FLAG = ("orch", "disk@box", "disk-usage-high")


def check(job_queue: SQLiteJobQueue, at: float, used: int | None, repo: str | None = REPO):
    return disk_wake.check(job_queue, repo, "box", at, used_bytes=used, limit=LIMIT)


def wakes(job_queue: SQLiteJobQueue) -> list[tuple[object, ...]]:
    with contextlib.closing(job_queue.connect()) as connection:
        return [tuple(row) for row in connection.execute(
            "SELECT action, recipient, ticket_id, dedupe_key FROM jobs ORDER BY created_at, dedupe_key")]


def flags(job_queue: SQLiteJobQueue) -> list[tuple[object, ...]]:
    with contextlib.closing(job_queue.connect()) as connection:
        with contextlib.suppress(Exception):
            return [tuple(row) for row in connection.execute(
                "SELECT repo, ticket_id, reason, detail, raised_at FROM needs_attention")]
    return []


@pytest.fixture
def job_queue(tmp_path: Path) -> SQLiteJobQueue:
    return SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: MORNING)


def test_over_the_line_raises_the_flag_and_queues_one_grok_wake(job_queue: SQLiteJobQueue) -> None:
    check(job_queue, MORNING, OVER)
    [(repo, ticket, reason, detail, raised_at)] = flags(job_queue)
    assert (repo, ticket, reason, raised_at) == (*FLAG, MORNING)
    assert "312.0 GiB" in detail and "300 GiB" in detail and "box" in detail
    assert wakes(job_queue) == [("disk-usage-high", "grok", "disk@box", "disk-usage-high:owner/factory:2026-11-30")]
    with contextlib.closing(job_queue.connect()) as connection:
        [(timeout, body)] = connection.execute("SELECT timeout_seconds, detail FROM jobs").fetchall()
    assert timeout == DAY
    body = json.loads(body)
    assert (body["host"], body["used_bytes"], body["limit_bytes"]) == ("box", OVER, LIMIT)
    assert "Max" in body["detail"] and "Do not delete" in body["detail"]
    assert "disk-usage-high" in queue.ACTIONS


def test_a_second_check_the_same_utc_day_queues_no_second_wake(job_queue: SQLiteJobQueue) -> None:
    check(job_queue, MORNING, OVER)
    check(job_queue, EVENING, OVER + GIB)
    assert len(wakes(job_queue)) == 1
    [flag] = flags(job_queue)
    assert flag[:3] == FLAG and flag[4] == MORNING and "313.0 GiB" in flag[3]


def test_still_over_the_next_utc_day_queues_a_second_wake(job_queue: SQLiteJobQueue) -> None:
    check(job_queue, MORNING, OVER)
    check(job_queue, NEXT_DAY, OVER)
    assert [row[3] for row in wakes(job_queue)] == [
        "disk-usage-high:owner/factory:2026-11-30", "disk-usage-high:owner/factory:2026-12-01"]
    assert len(flags(job_queue)) == 1


@pytest.mark.parametrize("used", [LIMIT, LIMIT - GIB])
def test_dropping_to_the_line_clears_the_flag_and_leaves_queued_wakes(job_queue: SQLiteJobQueue, used: int) -> None:
    check(job_queue, MORNING, OVER)
    check(job_queue, EVENING, used)
    assert flags(job_queue) == []
    assert len(wakes(job_queue)) == 1


def test_a_failed_measure_changes_nothing(job_queue: SQLiteJobQueue) -> None:
    check(job_queue, MORNING, OVER)
    check(job_queue, NEXT_DAY, None)
    assert len(flags(job_queue)) == 1 and len(wakes(job_queue)) == 1


def test_no_repo_raises_the_flag_but_queues_no_wake(job_queue: SQLiteJobQueue) -> None:
    check(job_queue, MORNING, OVER, repo=None)
    assert [flag[:3] for flag in flags(job_queue)] == [FLAG]
    assert wakes(job_queue) == []


def test_a_new_orch_host_under_the_line_clears_the_old_hosts_flag(job_queue: SQLiteJobQueue) -> None:
    check(job_queue, MORNING, OVER)
    disk_wake.check(job_queue, REPO, "pc", EVENING, used_bytes=120 * GIB, limit=LIMIT)
    assert flags(job_queue) == []


def test_a_renamed_orch_host_gets_one_wake_a_day_and_one_flag(job_queue: SQLiteJobQueue) -> None:
    disk_wake.check(job_queue, REPO, "old-name", MORNING, used_bytes=400 * GIB, limit=LIMIT)
    disk_wake.check(job_queue, REPO, "new-name", EVENING, used_bytes=400 * GIB, limit=LIMIT)
    assert [row[2] for row in wakes(job_queue)] == ["disk@old-name"]
    assert [flag[:3] for flag in flags(job_queue)] == [("orch", "disk@new-name", "disk-usage-high")]
    disk_wake.check(job_queue, REPO, "new-name", NEXT_DAY, used_bytes=200 * GIB, limit=LIMIT)
    assert flags(job_queue) == []


@pytest.mark.parametrize("environ, expected", [
    ({}, 300 * GIB),
    ({"ORCH_DISK_ALERT_GIB": "250"}, 250 * GIB),
    ({"ORCH_DISK_ALERT_GIB": "0.5"}, GIB // 2),
    ({"ORCH_DISK_ALERT_GIB": "lots"}, 300 * GIB),
    ({"ORCH_DISK_ALERT_GIB": "0"}, 300 * GIB),
    ({"ORCH_DISK_ALERT_GIB": "-5"}, 300 * GIB),
    ({"ORCH_DISK_ALERT_GIB": "nan"}, 300 * GIB),
    ({"ORCH_DISK_ALERT_GIB": "inf"}, 300 * GIB),
])
def test_the_alert_line_is_300_gib_unless_the_env_names_a_positive_number(environ, expected) -> None:
    assert health.disk_alert_bytes(environ) == expected


def test_announce_measures_root_on_the_orch_host_against_the_env_line(
    job_queue: SQLiteJobQueue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = poller(tmp_path, sign_ins=False).dispatcher.devices.config
    host = health.orch_host(config)
    disk_wake.announce(job_queue, REPO, config, MORNING)
    assert flags(job_queue) == [] and wakes(job_queue) == []
    monkeypatch.setenv("ORCH_DISK_ALERT_GIB", "0.000001")
    disk_wake.announce(job_queue, REPO, config, MORNING)
    assert [flag[:3] for flag in flags(job_queue)] == [("orch", f"disk@{host}", "disk-usage-high")]
    assert [row[:3] for row in wakes(job_queue)] == [("disk-usage-high", "grok", f"disk@{host}")]


def test_box_storage_reports_the_used_bytes(tmp_path: Path) -> None:
    fake = SimpleNamespace(f_blocks=1000, f_bfree=400, f_bavail=350, f_frsize=4096, f_files=10, f_ffree=5)
    [entry] = health.box_storage("box", [tmp_path], statvfs=lambda path: fake)
    assert entry.used_bytes == 600 * 4096


def test_check_disk_runs_at_most_once_an_hour(tmp_path: Path) -> None:
    calls: list[float] = []
    world = poller(tmp_path, sign_ins=False)
    monitor = DeviceMonitor(world.pool, world.dispatcher.devices.config, world.transport,
                            alive=lambda *_: False, disk_wake=lambda config, now: calls.append(now))
    ran = [monitor.check_disk(at) for at in (100.0, 200.0, 3699.0, 3700.0, 7299.0, 7300.0)]
    assert ran == [True, False, False, True, False, True]
    assert calls == [100.0, 3700.0, 7300.0]


def disk_poller(tmp_path: Path, wake_for):
    world = poller(tmp_path, sign_ins=False)
    world.dispatcher.devices = DeviceMonitor(
        world.pool, world.dispatcher.devices.config, world.transport, alive=lambda *_: False,
        machines_path=world.machines, disk_wake=wake_for(world.queue))
    return world


def test_a_disk_wake_error_is_recorded_and_the_poll_goes_on(tmp_path: Path) -> None:
    def broken(config, now: float) -> None:
        raise RuntimeError("statvfs failed")

    world = disk_poller(tmp_path, lambda job_queue: broken)
    world.poll(400.0)
    errors = poll_errors(world.queue)
    assert [repo for repo, _ in errors] == ["devices"]
    assert errors[0][1].startswith("disk wake:")
    world.poll(500.0)


def test_an_undelivered_disk_wake_that_times_out_is_not_retried(tmp_path: Path) -> None:
    world = disk_poller(tmp_path, lambda job_queue: (
        lambda config, now: disk_wake.check(job_queue, REPO, "box", now, used_bytes=OVER, limit=LIMIT)))
    world.dispatcher.grok_delivery = RaisingGrokDelivery(OSError("webhook down"))
    world.poll(60.0)
    for at in (DAY + 60.0, DAY + 120.0):
        world.poll(at)
        with contextlib.closing(world.queue.connect()) as connection:
            rows = [tuple(row) for row in connection.execute(
                "SELECT action, state, failure_handled, attempt FROM jobs ORDER BY created_at")]
            assert rows[0] == ("disk-usage-high", "failed", 1, 1)
            assert [row for row in rows if row[3] != 1] == []
            assert connection.execute("SELECT * FROM ticket_state").fetchall() == []
