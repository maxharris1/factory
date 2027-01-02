from __future__ import annotations

import json
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import account_doctor, device_pool, job_state, lane_limit, qa_cloud, qa_runners, usage_readings
from lib.commands import cloud_dev as cloud_dev_command
from lib.device_pool import (
    UNREAD_HEADROOM,
    UNREAD_RATE,
    DevicePool,
    account_loads,
    free_slots,
    orphan_slot,
    placement_blocks,
    used_slots,
)
from lib.dispatcher import Dispatcher
from lib.machines_yml import MachinesConfig, load_machines_yml
from lib.qa_runners import AccountState, ForecastFull, LaunchFailed, UsageLimit
from lib.qa_runners.claude_cloud import ClaudeCloudRunner
from lib.qa_runners.pool import AccountPool
from lib.queue import JobRequest, SQLiteJobQueue, _ensure_job_events
from lib.usage_readings import parse_get_usage
from tests.test_dispatcher import TRUSTED_LOGINS, FakeGrokDelivery, FakeReviewActions
from tests.test_pair_placement import claims, local, remote
from tests.test_qa_claude_cloud import (
    _bot_transport, _calls, _fresh, _lane, _launch_accounts, _runner, _runner_ignoring_synthetic_commits, _ssh_runner,
)
from tests.test_qa_cloud import OTHER, REPO, Lab
from tests.test_usage_readings import reply

NOW = 1_800_000_000.0
HOUR = 3600
DAY = 24 * HOUR

TWO_ON_BOX = (
    "accounts:\n"
    "  - {id: claude-a, harness: claude}\n"
    "  - {id: claude-b, harness: claude, signed_in_on: [box]}\n"
    "devices:\n" + local(8, "{claude: {bot: claude-bot, account: claude-a}, codex: codex-bot}")
)


A_ON_FULL_BOX_B_ON_FAR = (
    "accounts:\n"
    "  - {id: claude-a, harness: claude}\n"
    "  - {id: claude-b, harness: claude}\n"
    "devices:\n"
    + local(1, "{claude: {bot: claude-bot, account: claude-a}, codex: codex-bot}")
    + remote("far", 8, "{claude: {bot: claude-bot, account: claude-b}, codex: codex-bot}")
)


def build(
    tmp_path: Path, now: list[float], text: str = TWO_ON_BOX
) -> tuple[DevicePool, SQLiteJobQueue, MachinesConfig]:
    path = tmp_path / "machines.yml"
    path.write_text(text, encoding="utf-8")
    config, findings = load_machines_yml(path)
    assert config is not None, findings
    queue = SQLiteJobQueue(tmp_path / "d.db", clock=lambda: now[0])
    return DevicePool(queue, config), queue, config


def read(
    queue: SQLiteJobQueue, account: str, used: float, at: float, windows: tuple[str, ...] = usage_readings.WINDOWS
) -> None:
    store(queue, account, "box", [usage_readings.Reading(window, used, int(NOW) + 3600, at) for window in windows])


def week(
    queue: SQLiteJobQueue,
    account: str,
    used: float,
    resets_in: float,
    five_hour: tuple[float, float] = (0.0, 5 * HOUR),
    at: float = NOW - 60,
) -> None:
    store(
        queue,
        account,
        "box",
        [
            usage_readings.Reading("seven_day", used, int(NOW + resets_in), at),
            usage_readings.Reading("five_hour", five_hour[0], int(NOW + five_hour[1]), at),
        ],
    )


def store(queue: SQLiteJobQueue, account: str, device: str, readings: list[usage_readings.Reading]) -> None:
    with queue.connect() as connection:
        connection.execute(usage_readings.ACCOUNT_READINGS_DDL)
        for r in readings:
            connection.execute(
                usage_readings.ACCOUNT_READINGS_UPSERT,
                (account, device, r.window, "claude", "claude-bot", r.used, r.resets_at, r.observed_at, "probe",
                 r.absent, r.observed_at, None, None),
            )


def test_the_account_with_more_fresh_headroom_wins_before_fewer_running_jobs(tmp_path: Path) -> None:
    pool, queue, _ = build(tmp_path, [NOW])
    read(queue, "claude-a", 0.70, NOW - 60)
    read(queue, "claude-b", 0.30, NOW - 60)

    assert claims(pool, queue, 3) == [("box", "claude-b")] * 3, "0.70 left beats 0.30 even at 2 running"


def test_a_burst_within_one_reading_alternates_between_two_equal_accounts(tmp_path: Path) -> None:
    pool, queue, _ = build(tmp_path, [NOW])
    read(queue, "claude-a", 0.40, NOW - 60)
    read(queue, "claude-b", 0.40, NOW - 60)

    assert [account for _, account in claims(pool, queue, 5)] == [
        "claude-a", "claude-b", "claude-a", "claude-b", "claude-a",
    ]


def test_a_new_reading_clears_the_pending_charge(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, config = build(tmp_path, now)
    resets = {w: int(NOW) + 3600 for w in usage_readings.WINDOWS}
    observe_windows(queue, "claude-a", {"five_hour": 0.40, "seven_day": 0.40}, NOW - 60, resets)
    observe_windows(queue, "claude-b", {"five_hour": 0.43, "seven_day": 0.43}, NOW - 60, resets)
    assert claims(pool, queue, 1) == [("box", "claude-a")]

    observe_windows(queue, "claude-a", {"five_hour": 0.40, "seven_day": 0.40}, NOW + 10, resets)
    with queue.connect() as connection:
        loads = account_loads(connection, config, NOW + 10)
    assert loads.read == frozenset({"claude-a", "claude-b"})
    assert loads.committed["claude-a"] == pytest.approx({"five_hour": 0.02, "seven_day": 0.02})

    observe_windows(queue, "claude-a", {"five_hour": 0.42, "seven_day": 0.42}, NOW + 30, resets)
    with queue.connect() as connection:
        loads = account_loads(connection, config, NOW + 30)
    assert loads.committed["claude-a"] == pytest.approx({"five_hour": 0.0, "seven_day": 0.0})
    now[0] = NOW + 30
    assert claims(pool, queue, 1) == [("box", "claude-a")], "the 0.02 rise covered the running job's estimate"


def test_a_probe_with_no_number_keeps_the_pending_charge(tmp_path: Path) -> None:
    pool, queue, _ = build(tmp_path, [NOW])
    read(queue, "claude-a", 0.40, NOW - 60, windows=("seven_day",))
    read(queue, "claude-b", 0.41, NOW - 60, windows=("seven_day",))
    assert claims(pool, queue, 1) == [("box", "claude-a")]

    store(queue, "claude-a", "pc", parse_get_usage(reply({}, available=False), NOW + 30))
    assert claims(pool, queue, 1) == [("box", "claude-b")], "the empty probe measured none of claude-a's jobs"


def test_an_account_with_no_fresh_reading_ranks_at_the_unread_rate(tmp_path: Path) -> None:
    pool, queue, config = build(tmp_path, [NOW])
    read(queue, "claude-a", 0.99, NOW - 2 * usage_readings.STALE_SECONDS)
    with queue.connect() as connection:
        first = account_loads(connection, config, NOW)
        again = account_loads(connection, config, NOW)
    assert first.score_of("claude-a") == UNREAD_RATE, "a stale reading"
    assert first.score_of("claude-b") == UNREAD_RATE, "no row at all"
    assert first.score == again.score

    week(queue, "claude-b", 0.60, 7 * DAY)
    assert claims(pool, queue, 1) == [("box", "claude-a")], "0.057 a day is under the unread rate"
    with queue.connect() as connection:
        loads = account_loads(connection, config, NOW)
        assert loads.score_of("claude-a") == round((UNREAD_HEADROOM - usage_readings.DEFAULT_COST) / 7, 6)
        assert loads.score == account_loads(connection, config, NOW).score

    week(queue, "claude-b", 0.30, 7 * DAY, at=NOW - 30)
    assert claims(pool, queue, 1) == [("box", "claude-b")], "0.1 a day beats the unread rate"


def test_a_floored_account_is_skipped(tmp_path: Path) -> None:
    pool, queue, config = build(tmp_path, [NOW])
    read(queue, "claude-a", 1.0, NOW - 60)
    read(queue, "claude-b", 0.80, NOW - 60)

    assert not placement_blocks(queue, config, None).blocks("box", "claude")
    assert claims(pool, queue, 4) == [("box", "claude-b")] * 4, "0.0 left is held"


def test_a_queued_job_behind_floored_accounts_waits_and_does_not_time_out(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, config = build(tmp_path, now)
    read(queue, "claude-a", 1.0, NOW - 60)
    read(queue, "claude-b", 1.0, NOW - 60)
    job_id = queue.enqueue(
        JobRequest("owner/repo", "floored", "build", "claude", "go-floored", 600),
        dedupe_key="claude:floored",
    ).id

    blocked = placement_blocks(queue, config, None)
    assert blocked.blocks("box", "claude") and not blocked.blocks("box", "codex")
    assert free_slots(config, "claude", used_slots(queue, config), blocked) == 0
    assert pool.claim("claude") is None

    dispatcher = Dispatcher(
        queue.path,
        queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(),
        grok_delivery=FakeGrokDelivery(),
        devices=SimpleNamespace(config=config, pool=pool, reconcile=lambda *_: None),
    )
    now[0] = NOW + 601
    dispatcher.reconcile_jobs()

    (job,) = [job for job in queue.outstanding() if job.id == job_id]
    assert job.state == "queued", "not timed out while no account can take it"
    assert job.last_activity_at == NOW + 601, "its queue wait restarted"


def test_equal_adjusted_scores_go_to_the_account_running_fewer_jobs(tmp_path: Path) -> None:
    pool, queue, _ = build(tmp_path, [NOW])
    read(queue, "claude-a", 0.80, NOW - 60)
    read(queue, "claude-b", 0.82, NOW - 60)

    assert claims(pool, queue, 2) == [("box", "claude-a"), ("box", "claude-b")], "0.20 less one charge ties 0.18"


def test_a_queued_job_keeps_its_timeout_through_a_floor_that_clears(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, config = build(tmp_path, now)
    read(queue, "claude-a", 1.0, NOW - 60)
    read(queue, "claude-b", 1.0, NOW - 60)
    with queue.connect() as connection:
        connection.execute(f"UPDATE {usage_readings.ACCOUNT_READINGS} SET resets_at = ?", (int(NOW) + 590,))
    job_id = queue.enqueue(
        JobRequest("owner/repo", "floored", "build", "claude", "go-floored", 600),
        dedupe_key="claude:floored",
    ).id
    assert pool.claim("claude") is None

    dispatcher = Dispatcher(
        queue.path,
        queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(),
        grok_delivery=FakeGrokDelivery(),
        devices=SimpleNamespace(config=config, pool=pool, reconcile=lambda *_: None),
    )
    for seconds in range(60, 601, 60):
        now[0] = NOW + seconds
        dispatcher.reconcile_jobs()

    assert not placement_blocks(queue, config, None).blocks("box", "claude"), "the windows reset at +590"
    (job,) = [job for job in queue.outstanding() if job.id == job_id]
    assert job.state == "queued", "the floor's hold did not use up its timeout"
    assert pool.claim("claude") is not None


def _capped(config: MachinesConfig) -> MachinesConfig:
    return replace(
        config, accounts=tuple(replace(a, max_jobs=1) if a.id == "claude-a" else a for a in config.accounts)
    )


@pytest.mark.parametrize(
    ("text", "shape"),
    [(TWO_ON_BOX, _capped), (A_ON_FULL_BOX_B_ON_FAR, lambda config: config)],
    ids=["other-account-at-max-jobs", "other-account-device-full"],
)
def test_a_queued_job_keeps_its_timeout_while_a_floor_blocks_the_only_free_alternative(
    tmp_path: Path, text: str, shape
) -> None:
    now = [NOW]
    _, queue, config = build(tmp_path, now, text)
    config = shape(config)
    pool = DevicePool(queue, config)
    read(queue, "claude-a", 0.30, NOW - 60)
    read(queue, "claude-b", 1.0, NOW - 60)
    with queue.connect() as connection:
        connection.execute(f"UPDATE {usage_readings.ACCOUNT_READINGS} SET resets_at = ?", (int(NOW) + 590,))
    busy = queue.enqueue(JobRequest("owner/repo", "busy", "build", "claude", "go-busy", 5400), dedupe_key="busy")
    assert pool.claim("claude")[1].account == "claude-a"
    waiting = queue.enqueue(
        JobRequest("owner/repo", "wait", "build", "claude", "go-wait", 600), dedupe_key="wait"
    ).id

    dispatcher = Dispatcher(
        queue.path,
        queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(),
        grok_delivery=FakeGrokDelivery(),
        devices=SimpleNamespace(config=config, pool=pool, reconcile=lambda *_: None),
    )
    for seconds in range(60, 601, 60):
        now[0] = NOW + seconds
        queue.heartbeat(busy.id, owner="claude")
        if seconds < 600:
            assert pool.claim("claude") is None, "a is busy and b is under the floor"
        dispatcher.reconcile_jobs()

    with queue.connect() as connection:
        (state,) = connection.execute("SELECT state FROM jobs WHERE id = ?", (waiting,)).fetchone()
    assert state == "queued", "the floor's hold did not use up its timeout"
    assert pool.claim("claude")[1].account == "claude-b"


def test_expiring_quota_beats_a_fresh_week(tmp_path: Path) -> None:
    pool, queue, _ = build(tmp_path, [NOW])
    week(queue, "claude-a", 0.0, 7 * DAY)
    week(queue, "claude-b", 0.72, DAY, five_hour=(0.10, 4 * HOUR))

    assert claims(pool, queue, 1) == [("box", "claude-b")], "0.28 a day beats 0.143"


def test_a_tight_five_hour_window_shifts_work_until_it_resets(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, _ = build(tmp_path, now)
    week(queue, "claude-a", 0.0, 3 * DAY)
    week(queue, "claude-b", 0.60, DAY, five_hour=(0.94, 5 * HOUR))

    assert claims(pool, queue, 1) == [("box", "claude-a")], "b's five_hour leaves 0.288 a day against a's 0.333"

    now[0] = NOW + 5 * HOUR
    assert claims(pool, queue, 1) == [("box", "claude-b")], "b's five_hour reset: 0.505 a day"


def test_a_five_hour_window_under_the_floor_holds_the_account(tmp_path: Path) -> None:
    pool, queue, _ = build(tmp_path, [NOW])
    week(queue, "claude-a", 0.0, 7 * DAY)
    week(queue, "claude-b", 0.60, DAY, five_hour=(1.0, 5 * HOUR))

    assert claims(pool, queue, 2) == [("box", "claude-a")] * 2


def test_the_pending_charge_moves_a_burst_to_the_other_account(tmp_path: Path) -> None:
    pool, queue, _ = build(tmp_path, [NOW])
    week(queue, "claude-a", 0.0, 7 * DAY)
    week(queue, "claude-b", 0.85, DAY)

    assert claims(pool, queue, 2) == [("box", "claude-b"), ("box", "claude-a")], "0.15, then 0.13 under 0.143"


def test_an_account_near_its_reset_with_four_percent_left_is_chosen_at_the_default_floor(
    tmp_path: Path,
) -> None:
    pool, queue, config = build(tmp_path, [NOW])
    week(queue, "claude-a", 0.96, 2 * HOUR)
    week(queue, "claude-b", 0.19, 5 * DAY)

    with queue.connect() as connection:
        assert "claude-a" not in account_loads(connection, config, NOW).held
    assert claims(pool, queue, 1) == [("box", "claude-a")], "0.48 a day beats 0.162 at the default floor"
    with queue.connect() as connection:
        loads = account_loads(connection, config, NOW)
    assert loads.score_of("claude-a") > loads.score_of("claude-b")
    assert claims(pool, queue, 1) == [("box", "claude-b")], "running plus next is over the 0.04 left"
    assert "claude-a" not in loads.held | loads.closed

    floored_dir = tmp_path / "floored"
    floored_dir.mkdir()
    floored_pool, floored_queue, floored_config = build(
        floored_dir, [NOW], "headroom_floor: 0.05\n" + TWO_ON_BOX
    )
    week(floored_queue, "claude-a", 0.96, 2 * HOUR)
    week(floored_queue, "claude-b", 0.19, 5 * DAY)

    with floored_queue.connect() as connection:
        assert "claude-a" in account_loads(connection, floored_config, NOW).held
    assert claims(floored_pool, floored_queue, 1) == [("box", "claude-b")], "0.04 left is under 0.05 floor"


ONE_ACCOUNT = (
    "accounts:\n"
    "  - {id: claude-a, harness: claude}\n"
    "devices:\n" + local(8, "{claude: {bot: claude-bot, account: claude-a}, codex: codex-bot}")
)
RESETS_AT = int(NOW) + 5 * HOUR


def start(pool: DevicePool, queue: SQLiteJobQueue, name: str, repo: str = "owner/repo") -> str:
    queue.enqueue(JobRequest(repo, name, "build", "claude", f"go-{name}", 5400), dedupe_key=name)
    claimed = pool.claim("claude")
    assert claimed is not None
    return claimed[0].id


def observe(queue: SQLiteJobQueue, used: float, at: float, resets_at: int = RESETS_AT) -> None:
    with queue.connect() as connection:
        usage_readings.store(
            connection,
            harness="claude",
            bot="claude-bot",
            device="box",
            job_id="probe",
            readings=[usage_readings.Reading("five_hour", used, resets_at, at)],
            account="claude-a",
        )


def rows(queue: SQLiteJobQueue, sql: str, *values: object) -> list[tuple[object, ...]]:
    with queue.connect() as connection:
        return [tuple(row) for row in connection.execute(sql, values)]


def attributed(queue: SQLiteJobQueue, job_id: str) -> tuple[object, ...]:
    (row,) = rows(
        queue,
        "SELECT start_used, end_used, cost, crossed_reset FROM usage_job_windows"
        " JOIN usage_jobs ON id = usage_job_id WHERE job_id = ? AND window = 'five_hour'",
        job_id,
    )
    return row


def test_usage_deltas_are_split_between_concurrent_jobs_and_dropped_across_a_reset(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    observe(queue, 0.10, NOW)
    first = start(pool, queue, "first")
    now[0] = NOW + 60
    second = start(pool, queue, "second")

    observe(queue, 0.40, NOW + 120)
    assert attributed(queue, first) == pytest.approx((0.10, 0.40, 0.20, 0)), "120 of 180 overlapping seconds"
    assert attributed(queue, second) == pytest.approx((0.10, 0.40, 0.10, 0)), "60 of 180 overlapping seconds"

    observe(queue, 0.90, NOW + 90)
    observe(queue, 0.90, NOW + 120)
    assert rows(queue, "SELECT used, observed_at FROM usage_samples ORDER BY observed_at") == [
        (0.10, NOW), (0.40, NOW + 120),
    ], "an out-of-order or repeated reading is ignored"

    now[0] = NOW + 180
    assert pool.release(first, owner="claude")
    observe(queue, 0.49, NOW + 240)
    assert attributed(queue, first) == pytest.approx((0.10, 0.49, 0.23, 0)), "it ran 60 of the 120 seconds"
    assert attributed(queue, second) == pytest.approx((0.10, 0.49, 0.16, 0))

    with queue.connect() as connection:
        orphan_slot(connection, second, NOW + 240)
    assert rows(queue, "SELECT job_id, ended_at FROM usage_jobs ORDER BY id") == [
        (first, NOW + 180), (second, NOW + 240),
    ]
    observe(queue, 0.60, NOW + 300)
    assert rows(queue, "SELECT SUM(cost) FROM usage_job_windows") == [(pytest.approx(0.39),)], "idle usage is no job's"

    now[0] = NOW + 300
    third = start(pool, queue, "third")
    observe(queue, 0.65, NOW + 360)
    observe(queue, 0.95, NOW + 420, RESETS_AT + 5 * HOUR)
    assert attributed(queue, third) == pytest.approx((0.60, 0.95, 0.05, 1)), "a new window's usage is not a delta"
    observe(queue, 0.97, NOW + 480, RESETS_AT + 5 * HOUR)
    assert attributed(queue, third) == pytest.approx((0.60, 0.97, 0.07, 1)), "the mark outlives later deltas"

    now[0] = NOW + 480
    assert pool.release(third, owner="claude")
    fourth = start(pool, queue, "fourth")
    observe(queue, 0.50, NOW + 540, RESETS_AT + 5 * HOUR)
    assert attributed(queue, fourth) == pytest.approx((0.97, 0.50, 0.0, 1)), "usage dropped"


def test_a_job_whose_slot_was_freed_elsewhere_stops_taking_usage(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    observe(queue, 0.10, NOW)
    job_id = start(pool, queue, "freed")
    with queue.connect() as connection:
        connection.execute("DELETE FROM device_slots WHERE job_id = ?", (job_id,))

    observe(queue, 0.20, NOW + 60)
    observe(queue, 0.50, NOW + 120)

    assert rows(queue, "SELECT ended_at FROM usage_jobs") == [(NOW + 60,)]
    assert attributed(queue, job_id) == pytest.approx((0.10, 0.20, 0.10, 0))


def test_usage_history_is_pruned_and_unstarted_requeue_is_discarded(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    observe(queue, 0.10, NOW)
    job_id = start(pool, queue, "retried", repo="Owner/Repo")
    assert rows(
        queue, "SELECT job_id, kind, account, harness, action, project, started_at, ended_at FROM usage_jobs"
    ) == [(job_id, "device", "claude-a", "claude", "build", "owner/repo", NOW, None)]

    observe(queue, 0.20, NOW + 60)
    now[0] = NOW + 60
    with queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'queued' WHERE id = ?", (job_id,))
    assert pool.claim("claude")[0].id == job_id
    observe(queue, 0.30, NOW + 120)
    assert rows(queue, "SELECT COUNT(*) FROM usage_job_windows") == [(2,)]
    with queue.connect() as connection:
        connection.execute("UPDATE device_slots SET runner_pid = 77 WHERE job_id = ?", (job_id,))
    assert pool.requeue_unstarted(job_id, owner="claude", runner=77, reason="start failed")
    assert rows(queue, "SELECT job_id, ended_at FROM usage_jobs") == [(job_id, NOW + 60)], "the run before it stays"
    assert rows(queue, "SELECT cost FROM usage_job_windows") == [(pytest.approx(0.10),)]

    assert pool.claim("claude")[0].id == job_id
    observe(queue, 0.40, NOW + 15 * DAY)
    assert rows(queue, "SELECT observed_at FROM usage_samples") == [(NOW + 15 * DAY,)], "samples last 14 days"
    assert rows(queue, "SELECT COUNT(*) FROM usage_jobs") == [(2,)], "ended jobs last 30 days"

    observe(queue, 0.50, NOW + 31 * DAY)
    assert rows(queue, "SELECT started_at, ended_at FROM usage_jobs") == [(NOW + 60, None)], "an open job is kept"
    assert rows(queue, "SELECT COUNT(*) FROM usage_job_windows") == [(1,)]


def rollout(
    queue: SQLiteJobQueue, account: str, used_percent: float, at: float, seen: float, **stored: float
) -> None:
    event = {
        "timestamp": datetime.fromtimestamp(at, timezone.utc).isoformat(),
        "rate_limits": {"primary": {"window_minutes": 300, "used_percent": used_percent, "resets_at": RESETS_AT}},
    }
    with queue.connect() as connection:
        usage_readings.store(
            connection,
            harness="codex",
            bot="codex-bot",
            device="box",
            job_id="probe",
            readings=usage_readings.parse_codex(event, seen),
            account=account,
            **stored,
        )


def test_replayed_readings_stay_ignored_after_their_samples_are_pruned(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    job_id = start(pool, queue, "replayed")
    for used, at in ((10, NOW), (20, NOW + 60), (30, NOW + 120)):
        rollout(queue, "claude-a", used, at, at)
    now[0] = NOW + 120
    assert pool.release(job_id, owner="claude")
    assert attributed(queue, job_id) == pytest.approx((0.10, 0.30, 0.20, 0))

    later = NOW + 15 * DAY
    rollout(queue, "codex-b", 5, later, later)
    for used, at in ((10, NOW), (20, NOW + 60), (30, NOW + 120)):
        rollout(queue, "claude-a", used, at, later)

    assert attributed(queue, job_id) == pytest.approx((0.10, 0.30, 0.20, 0)), "a replay is never charged again"
    assert rows(queue, "SELECT observed_at FROM usage_samples WHERE account = 'claude-a'") == [
        (NOW + 120,),
    ], "only the newest sample outlives retention"
    rollout(queue, "claude-a", 40, NOW + 180, later)
    assert rows(queue, "SELECT MAX(observed_at) FROM usage_samples WHERE account = 'claude-a'") == [(NOW + 180,)]


@pytest.mark.parametrize("path", ["requeue_unstarted", "requeue_unreachable", "fail_lagging", "queue.release"])
def test_a_claim_that_never_started_leaves_its_usage_to_the_running_job(tmp_path: Path, path: str) -> None:
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    observe(queue, 0.10, NOW)
    running, unstarted = start(pool, queue, "running"), start(pool, queue, "unstarted")
    with queue.connect() as connection:
        connection.execute("UPDATE device_slots SET runner_pid = 20, worker_pid = 30 WHERE job_id = ?", (running,))
        connection.execute("UPDATE device_slots SET runner_pid = 21 WHERE job_id = ?", (unstarted,))

    now[0] = NOW + 5
    guard = {"reason": "gone", "slot_guard": "runner_pid = ? AND worker_pid IS NULL", "slot_params": (21,)}
    with queue.connect() as connection:
        if path == "requeue_unstarted":
            assert job_state.requeue_unstarted(
                connection, unstarted, now=now[0], event=job_state.RELEASED_UNSTARTED, **guard
            )
        elif path == "requeue_unreachable":
            assert job_state.requeue_unreachable(connection, unstarted, device="box", now=now[0], **guard)
        elif path == "fail_lagging":
            assert job_state.fail_lagging(connection, unstarted, now=now[0], **guard)
    if path == "queue.release":
        queue.release(unstarted, owner="claude")

    observe(queue, 0.30, NOW + 60)
    assert attributed(queue, running) == pytest.approx((0.10, 0.30, 0.20, 0))
    assert rows(queue, "SELECT job_id FROM usage_jobs") == [(running,)]


def occupy(queue: SQLiteJobQueue, job_id: str, runner: int, worker: int | None = None) -> None:
    with queue.connect() as connection:
        connection.execute(
            "UPDATE device_slots SET runner_pid = ?, worker_pid = ? WHERE job_id = ?", (runner, worker, job_id)
        )


def requeue_unstarted(queue: SQLiteJobQueue, job_id: str, runner: int, at: float) -> None:
    with queue.connect() as connection:
        assert job_state.requeue_unstarted(
            connection, job_id, now=at, event=job_state.RELEASED_UNSTARTED, reason="gone",
            slot_guard="runner_pid = ? AND worker_pid IS NULL", slot_params=(runner,),
        )


@pytest.mark.parametrize("delivered", [60, 70], ids=["before the requeue", "after the requeue"])
def test_an_unstarted_claim_gives_back_its_share_whenever_the_reading_arrives(tmp_path: Path, delivered: int) -> None:
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    rollout(queue, "claude-a", 10, NOW, NOW, now=NOW)
    running, unstarted = start(pool, queue, "running"), start(pool, queue, "unstarted")
    occupy(queue, running, 20, 30)
    occupy(queue, unstarted, 21)

    if delivered == 60:
        rollout(queue, "claude-a", 30, NOW + 60, NOW + 60, now=NOW + 60)
        assert attributed(queue, running) == pytest.approx((0.10, 0.30, 0.10, 0)), "both claims are open"
    requeue_unstarted(queue, unstarted, 21, NOW + 65)
    if delivered == 70:
        rollout(queue, "claude-a", 30, NOW + 60, NOW + 70, now=NOW + 70)
    rollout(queue, "claude-a", 40, NOW + 120, NOW + 120, now=NOW + 120)
    now[0] = NOW + 120
    assert pool.release(running, owner="claude")

    assert attributed(queue, running) == pytest.approx((0.10, 0.40, 0.30, 0))
    assert rows(queue, "SELECT job_id FROM usage_jobs") == [(running,)]


@pytest.mark.parametrize("discard_after", [True, False], ids=["after the readings", "before the readings"])
def test_discarded_shares_go_to_the_jobs_that_overlapped_each_interval(tmp_path: Path, discard_after: bool) -> None:
    """Claims at 0 (first), 30 (two that never start) and 60 (second); first ends at 90."""
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    observe(queue, 0.10, NOW)
    first = start(pool, queue, "first")
    now[0] = NOW + 30
    unstarted = [start(pool, queue, name) for name in ("lost-1", "lost-2")]
    for runner, job_id in enumerate(unstarted, 21):
        occupy(queue, job_id, runner)
        if not discard_after:
            requeue_unstarted(queue, job_id, runner, NOW + 30)
    with queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'failed' WHERE state = 'queued'")
    now[0] = NOW + 60
    second = start(pool, queue, "second")
    observe(queue, 0.20, NOW + 60)
    now[0] = NOW + 90
    assert pool.release(first, owner="claude")
    observe(queue, 0.50, NOW + 120)
    now[0] = NOW + 120
    assert pool.release(second, owner="claude")
    observe(queue, 0.60, NOW + 180)
    observe(queue, 0.05, NOW + 240)
    if discard_after:
        for runner, job_id in enumerate(unstarted, 21):
            requeue_unstarted(queue, job_id, runner, NOW + 250)

    assert attributed(queue, first) == pytest.approx((0.10, 0.50, 0.20, 0)), "all of 0.10, then 30 of 90 seconds"
    assert attributed(queue, second) == pytest.approx((0.20, 0.50, 0.20, 0)), "60 of 90 seconds"
    assert rows(queue, "SELECT job_id FROM usage_jobs ORDER BY id") == [(first,), (second,)]
    assert rows(queue, "SELECT COUNT(*) FROM usage_job_windows") == [(2,)], "usage only they overlapped is idle"


@pytest.mark.parametrize("path", ["DevicePool", "job_state"])
@pytest.mark.parametrize("delivered", [58, 70], ids=["before the claim", "after the requeue"])
def test_a_claim_made_after_a_reading_was_split_gives_nothing_back(tmp_path: Path, delivered: int, path: str) -> None:
    """The reading is dated 60, so the claim at 59 seems to overlap it even when it came at 58."""
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    rollout(queue, "claude-a", 10, NOW, NOW, now=NOW)
    running = start(pool, queue, "running")
    occupy(queue, running, 20, 30)
    if delivered == 58:
        rollout(queue, "claude-a", 30, NOW + 60, NOW + 58, now=NOW + 58)
    now[0] = NOW + 59
    unstarted = start(pool, queue, "unstarted")
    occupy(queue, unstarted, 21)
    now[0] = NOW + 65
    if path == "DevicePool":
        assert pool.requeue_unstarted(unstarted, owner="claude", runner=21, reason="gone")
    else:
        requeue_unstarted(queue, unstarted, 21, NOW + 65)
    if delivered == 70:
        rollout(queue, "claude-a", 30, NOW + 60, NOW + 70, now=NOW + 70)
    rollout(queue, "claude-a", 40, NOW + 120, NOW + 120, now=NOW + 120)
    now[0] = NOW + 120
    assert pool.release(running, owner="claude")

    assert attributed(queue, running) == pytest.approx((0.10, 0.40, 0.30, 0))


def test_a_discarded_share_is_the_one_charged_before_another_job_ended_or_started(tmp_path: Path) -> None:
    """A reading dated 60 comes at 57: three open jobs split it, then one ends at 58 and another starts at 59."""
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    rollout(queue, "claude-a", 10, NOW, NOW, now=NOW)
    first, ended, unstarted = (start(pool, queue, name) for name in ("first", "ended", "unstarted"))
    occupy(queue, unstarted, 21)
    rollout(queue, "claude-a", 40, NOW + 60, NOW + 57, now=NOW + 57)
    now[0] = NOW + 58
    assert pool.release(ended, owner="claude")
    now[0] = NOW + 59
    late = start(pool, queue, "late")
    requeue_unstarted(queue, unstarted, 21, NOW + 65)

    assert attributed(queue, first) == pytest.approx((0.10, 0.40, 0.15, 0))
    assert attributed(queue, ended) == pytest.approx((0.10, 0.40, 0.15, 0))
    assert rows(queue, "SELECT job_id FROM usage_jobs ORDER BY id") == [(first,), (ended,), (late,)]
    assert rows(queue, "SELECT COUNT(*) FROM usage_job_windows") == [(2,)], "the late job was not there to share it"


def test_discarding_a_claim_leaves_a_reset_uncharged(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    observe(queue, 0.10, NOW)
    running, unstarted = start(pool, queue, "running"), start(pool, queue, "unstarted")
    occupy(queue, unstarted, 21)
    observe(queue, 0.30, NOW + 60)
    observe(queue, 0.90, NOW + 120, RESETS_AT + 5 * HOUR)
    requeue_unstarted(queue, unstarted, 21, NOW + 130)
    assert attributed(queue, running) == pytest.approx((0.10, 0.90, 0.20, 1))


@pytest.mark.parametrize("path", ["t6-retry", "requeue"])
def test_a_link_dropped_run_is_charged_until_its_slot_is_freed(tmp_path: Path, path: str) -> None:
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    rollout(queue, "claude-a", 10, NOW, NOW)
    now[0] = NOW + 100
    job_id = start(pool, queue, "dropped")
    with queue.connect() as connection:
        connection.execute("UPDATE device_slots SET worker_tag = 'tag' WHERE job_id = ?", (job_id,))
        connection.execute("UPDATE jobs SET state = 'failed', failure_handled = 0 WHERE id = ?", (job_id,))
        _ensure_job_events(connection)
        detail = f"box: no certain answer{job_state.LINK_DROP_TAG}tag"
        job_state.record_job_event(connection, job_id, job_state.LINK_DROP, detail, NOW + 200)

    now[0] = NOW + 300
    if path == "t6-retry":
        retry = JobRequest("owner/repo", "dropped", "build", "claude", "go-retry", 5400, attempt=2)
        assert queue.enqueue_retry(job_id, retry, dedupe_key="retry", release_link_drop=True)
    else:
        with queue.connect() as connection:
            assert job_state.requeue_link_drop(connection, job_id, now=now[0], reason="link drop")
    assert pool.placement(job_id) is None

    rollout(queue, "claude-a", 15, NOW + 50, NOW + 310)
    rollout(queue, "claude-a", 35, NOW + 300, NOW + 320)
    assert rows(queue, "SELECT started_at, ended_at FROM usage_jobs") == [(NOW + 100, NOW + 300)]
    assert attributed(queue, job_id) == pytest.approx((0.15, 0.35, 0.20, 0))


def test_a_cached_reading_never_ends_a_freed_run_before_the_reading_was_stored(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    rollout(queue, "claude-a", 10, NOW, NOW, now=NOW)
    now[0] = NOW + 100
    job_id = start(pool, queue, "freed")
    with queue.connect() as connection:
        connection.execute("DELETE FROM device_slots WHERE job_id = ?", (job_id,))

    rollout(queue, "claude-a", 15, NOW + 50, NOW + 310, now=NOW + 310)
    rollout(queue, "claude-a", 35, NOW + 300, NOW + 320, now=NOW + 320)
    assert rows(queue, "SELECT started_at, ended_at FROM usage_jobs") == [(NOW + 100, NOW + 310)]
    assert attributed(queue, job_id) == pytest.approx((0.15, 0.35, 0.20, 0))


@pytest.mark.parametrize("probed", [True, False], ids=["probe without a number", "no probe"])
def test_ended_jobs_are_pruned_without_a_numeric_reading(tmp_path: Path, probed: bool) -> None:
    now = [NOW]
    pool, queue, _ = build(tmp_path, now, ONE_ACCOUNT)
    for day in range(92):
        now[0] = NOW + day * DAY
        job_id = start(pool, queue, f"day-{day}")
        now[0] += 120
        assert pool.release(job_id, owner="claude")
        with queue.connect() as connection:
            connection.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (job_id,))
        if probed:
            with queue.connect() as connection:
                usage_readings.store(
                    connection, harness="claude", bot="claude-bot", device="box", job_id="probe",
                    readings=[usage_readings.missing("five_hour", now[0] + 60)], account="claude-a",
                )

    [(count, oldest)] = rows(queue, "SELECT COUNT(*), MIN(ended_at) FROM usage_jobs")
    last_write = now[0] + 60 if probed else now[0] - 120
    assert oldest >= last_write - 30 * DAY
    assert count == (30 if probed else 31), "jobs inside the 30 days stay"


def observe_windows(
    queue: SQLiteJobQueue,
    account: str,
    used_by_window: dict[str, float],
    at: float,
    resets: dict[str, int],
) -> None:
    with queue.connect() as connection:
        connection.execute(usage_readings.ACCOUNT_READINGS_DDL)
        usage_readings.store(
            connection,
            harness="claude",
            bot="claude-bot",
            device="box",
            job_id="probe",
            readings=[usage_readings.Reading(w, u, resets[w], at) for w, u in used_by_window.items()],
            account=account,
            own_login=(account == "claude-a"),
        )


def seed_ended_run(
    queue: SQLiteJobQueue,
    *,
    job_id: str,
    account: str,
    harness: str,
    action: str,
    project: str,
    window: str,
    cost: float | None,
    crossed_reset: int = 0,
    ended: bool = True,
    started_at: float | None = None,
    ended_at: float | None = None,
) -> int:
    start_ts = NOW - 120 if started_at is None else started_at
    end_ts = None if not ended else (NOW - 60 if ended_at is None else ended_at)
    with queue.connect() as connection:
        usage_readings.ensure_history_tables(connection)
        cur = connection.execute(
            "INSERT INTO usage_jobs (job_id, kind, account, harness, action, project, started_at, ended_at)"
            " VALUES (?, 'device', ?, ?, ?, ?, ?, ?)",
            (job_id, account, harness, action, project.lower(), start_ts, end_ts),
        )
        run_id = int(cur.lastrowid)
        if cost is not None:
            connection.execute(
                "INSERT INTO usage_job_windows (usage_job_id, window, start_used, end_used, cost, crossed_reset)"
                " VALUES (?, ?, 0.0, ?, ?, ?)",
                (run_id, window, cost, cost, crossed_reset),
            )
    return run_id


def test_the_p75_estimate_comes_from_attributed_history(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, config = build(tmp_path, now, ONE_ACCOUNT)
    resets = {"five_hour": int(NOW) + 5 * HOUR, "seven_day": int(NOW) + 7 * DAY}
    used = {"five_hour": 0.05, "seven_day": 0.02}
    observe_windows(queue, "claude-a", used, now[0], resets)

    deltas = [
        (0.06, 0.02),
        (0.02, 0.01),
        (0.20, 0.08),
        (0.04, 0.03),
        (0.10, 0.05),
    ]
    for index, (five_delta, seven_delta) in enumerate(deltas):
        now[0] += 10
        job_id = start(pool, queue, f"hist-{index}")
        now[0] += 50
        used = {
            "five_hour": round(used["five_hour"] + five_delta, 6),
            "seven_day": round(used["seven_day"] + seven_delta, 6),
        }
        observe_windows(queue, "claude-a", used, now[0], resets)
        assert pool.release(job_id, owner="claude")

    now[0] += 10
    next_job = start(pool, queue, "estimated")
    [(raw_estimate,)] = rows(queue, "SELECT estimate FROM usage_jobs WHERE job_id = ?", next_job)
    assert json.loads(str(raw_estimate)) == pytest.approx({"five_hour": 0.10, "seven_day": 0.05})

    with queue.connect() as connection:
        loads = account_loads(connection, config, now[0])
        readings = list(usage_readings.newest_by_account(usage_readings.stored(connection) or [], now[0])["claude-a"].values())
    expected_rate = usage_readings.burn_rate(readings, now[0], {"five_hour": 0.10, "seven_day": 0.05})
    assert loads.score_of("claude-a") == expected_rate
    assert loads.committed["claude-a"] == pytest.approx({"five_hour": 0.10, "seven_day": 0.05})
    assert usage_readings.burn_rate(readings, now[0], {"five_hour": 0.90, "seven_day": 0.0}) < expected_rate


def test_estimates_fall_back_through_buckets_to_the_default(tmp_path: Path) -> None:
    _, queue, _ = build(tmp_path, [NOW], ONE_ACCOUNT)
    with queue.connect() as connection:
        empty = usage_readings.estimate(
            connection, account="claude-a", harness="claude", action="build", project="Owner/App", window="five_hour"
        )
        assert empty == usage_readings.Cost(usage_readings.DEFAULT_COST, 0, "default")
        assert usage_readings.JOBS_TABLE not in usage_readings.tables(connection), "read-only when table is absent"

    exact_ids = [
        seed_ended_run(
            queue, job_id=f"exact-{i}", account="claude-a", harness="claude", action="build", project="owner/app",
            window="five_hour", cost=cost,
        )
        for i, cost in enumerate((0.10, 0.11, 0.12, 0.13, 0.14))
    ]
    seed_ended_run(
        queue, job_id="crossed", account="claude-a", harness="claude", action="build", project="owner/app",
        window="five_hour", cost=0.99, crossed_reset=1,
    )
    seed_ended_run(
        queue, job_id="open-run", account="claude-a", harness="claude", action="build", project="owner/app",
        window="five_hour", cost=0.99, ended=False,
    )
    seed_ended_run(
        queue, job_id="unmeasured", account="claude-a", harness="claude", action="build", project="owner/app",
        window="five_hour", cost=None,
    )
    acct_action_ids = [
        seed_ended_run(
            queue, job_id=f"acct-act-{i}", account="claude-a", harness="claude", action="build", project="owner/other",
            window="five_hour", cost=cost,
        )
        for i, cost in enumerate((0.20, 0.21, 0.22, 0.23, 0.24))
    ]
    harness_action_ids = [
        seed_ended_run(
            queue, job_id=f"harn-act-{i}", account="claude-b", harness="claude", action="build", project="owner/third",
            window="five_hour", cost=cost,
        )
        for i, cost in enumerate((0.30, 0.31, 0.32, 0.33, 0.34))
    ]
    harness_ids = [
        seed_ended_run(
            queue, job_id=f"harn-{i}", account="claude-b", harness="claude", action="review", project="owner/third",
            window="five_hour", cost=cost,
        )
        for i, cost in enumerate((0.40, 0.41, 0.42, 0.43, 0.44))
    ]

    def current() -> usage_readings.Cost:
        with queue.connect() as connection:
            return usage_readings.estimate(
                connection, account="claude-a", harness="claude", action="build", project="Owner/App", window="five_hour"
            )

    def drop(ids: list[int]) -> None:
        with queue.connect() as connection:
            connection.executemany("DELETE FROM usage_jobs WHERE id = ?", [(run_id,) for run_id in ids])

    res = current()
    assert res.bucket == "account,harness,action,project" and res.samples == 5 and res.value == pytest.approx(0.13)

    drop(exact_ids[:1])
    res = current()
    assert res.bucket == "account,harness,action" and res.samples == 9 and res.value == pytest.approx(0.22)

    drop(exact_ids[1:] + acct_action_ids[:1])
    res = current()
    assert res.bucket == "harness,action" and res.samples == 9 and res.value == pytest.approx(0.32)

    drop(acct_action_ids[1:] + harness_action_ids[:1])
    res = current()
    assert res.bucket == "harness" and res.samples == 9 and res.value == pytest.approx(0.42)

    drop(harness_action_ids[1:] + harness_ids[:1])
    res = current()
    assert res == usage_readings.Cost(usage_readings.DEFAULT_COST, 0, "default")


def test_a_running_job_counts_only_its_remaining_cost(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, config = build(tmp_path, now, ONE_ACCOUNT)
    for i in range(5):
        seed_ended_run(
            queue, job_id=f"seed-{i}", account="claude-a", harness="claude", action="build", project="owner/repo",
            window="five_hour", cost=0.10,
        )
    resets = {"five_hour": int(NOW) + 5 * HOUR, "seven_day": int(NOW) + 7 * DAY}
    observe_windows(queue, "claude-a", {"five_hour": 0.20, "seven_day": 0.10}, NOW, resets)

    job_id = start(pool, queue, "inflight")

    def check(expected_five_hour: float, at: float) -> None:
        with queue.connect() as connection:
            loads = account_loads(connection, config, at)
            readings = list(usage_readings.newest_by_account(usage_readings.stored(connection) or [], at)["claude-a"].values())
        assert loads.committed["claude-a"]["five_hour"] == pytest.approx(expected_five_hour)
        assert loads.score_of("claude-a") == usage_readings.burn_rate(readings, at, loads.committed["claude-a"])

    check(0.10, NOW)

    now[0] = NOW + 60
    observe_windows(queue, "claude-a", {"five_hour": 0.24, "seven_day": 0.10}, now[0], resets)
    check(0.06, now[0])

    now[0] = NOW + 120
    observe_windows(queue, "claude-a", {"five_hour": 0.32, "seven_day": 0.10}, now[0], resets)
    check(0.0, now[0])

    assert pool.release(job_id, owner="claude")
    with queue.connect() as connection:
        loads = account_loads(connection, config, now[0])
        readings = list(usage_readings.newest_by_account(usage_readings.stored(connection) or [], now[0])["claude-a"].values())
    assert "claude-a" not in loads.committed
    assert loads.score_of("claude-a") == usage_readings.burn_rate(readings, now[0], 0.0)

    legacy = start(pool, queue, "pre-upgrade")
    with queue.connect() as connection:
        connection.execute("UPDATE usage_jobs SET estimate = '{}' WHERE job_id = ?", (legacy,))
        loads = account_loads(connection, config, now[0])
        assert loads.committed["claude-a"] == pytest.approx(
            {"five_hour": usage_readings.DEFAULT_COST, "seven_day": usage_readings.DEFAULT_COST}
        )
        connection.execute("DELETE FROM device_slots WHERE job_id = ?", (legacy,))
        assert "claude-a" not in usage_readings.live_commitments(connection), "dead slot is ignored before sweep"

    with queue.connect() as connection:
        connection.execute("CREATE TABLE qa_lanes (lane_id TEXT NOT NULL, job_id TEXT NOT NULL, state TEXT NOT NULL)")
        connection.executemany(
            "INSERT INTO qa_lanes (lane_id, job_id, state) VALUES (?, 'qa-job', ?)",
            [("qa-live", "running"), ("qa-done", "done")],
        )
        for qa_id, est in (("qa-live", {"five_hour": 0.07, "seven_day": 0.04}), ("qa-done", {"five_hour": 0.50})):
            usage_readings.record_job_start(
                connection,
                job_id=qa_id,
                kind="qa",
                account="claude-qa",
                harness="claude",
                action="qa",
                project="owner/repo",
                started_at=now[0],
                estimate=est,
            )
        loads = account_loads(connection, config, now[0])
    assert loads.committed["claude-qa"] == pytest.approx({"five_hour": 0.07, "seven_day": 0.04})
    assert loads.score_of("claude-qa") == round((UNREAD_HEADROOM - 0.04) / 7, 6)


def test_the_flat_pending_charge_is_gone(tmp_path: Path) -> None:
    assert not hasattr(device_pool, "PENDING_CHARGE")
    now = [NOW]
    pool, queue, config = build(tmp_path, now)
    for i in range(5):
        seed_ended_run(
            queue, job_id=f"heavy-{i}", account="claude-a", harness="claude", action="build", project="owner/repo",
            window="seven_day", cost=0.12,
        )
    resets = {"five_hour": int(NOW) + 5 * HOUR, "seven_day": int(NOW) + 7 * DAY}
    observe_windows(queue, "claude-a", {"five_hour": 0.0, "seven_day": 0.0}, NOW - 60, resets)
    observe_windows(queue, "claude-b", {"five_hour": 0.0, "seven_day": 0.05}, NOW - 60, resets)

    assert claims(pool, queue, 2) == [("box", "claude-a"), ("box", "claude-b")], (
        "0.12 estimate drops claude-a below claude-b where 0.02 would have kept it ahead"
    )

    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO device_slots (job_id, device, harness, os_user, placed_at, account)"
            " VALUES ('legacy-slot', 'box', 'claude', 'claude-bot', ?, 'claude-b')",
            (NOW,),
        )
        loads = account_loads(connection, config, NOW)
    assert loads.committed["claude-b"]["seven_day"] == pytest.approx(0.12 + usage_readings.DEFAULT_COST)
    legacy = next(run for run in loads.live_runs["claude-b"] if run.job_id == "legacy-slot")
    assert (legacy.started_at, legacy.expected_seconds) == (NOW, 3600)


def test_expired_runs_do_not_count_toward_claim_estimates(tmp_path: Path) -> None:
    resets = {"five_hour": int(NOW) + 5 * HOUR, "seven_day": int(NOW) + 7 * DAY}

    def run_case(subdir: str, fifth_ended_at: float) -> tuple[list[tuple[str, str]], float]:
        pool, queue, _ = build(tmp_path / subdir, [NOW])
        for i in range(4):
            seed_ended_run(
                queue, job_id=f"fresh-{i}", account="claude-a", harness="claude", action="build",
                project="owner/repo", window="seven_day", cost=0.12,
            )
        seed_ended_run(
            queue, job_id="edge-run", account="claude-a", harness="claude", action="build",
            project="owner/repo", window="seven_day", cost=0.12,
            started_at=fifth_ended_at - 60, ended_at=fifth_ended_at,
        )
        observe_windows(queue, "claude-a", {"five_hour": 0.0, "seven_day": 0.0}, NOW - 30, resets)
        observe_windows(queue, "claude-b", {"five_hour": 0.0, "seven_day": 0.05}, NOW - 30, resets)
        placed = claims(pool, queue, 2)
        [(raw_estimate,)] = rows(
            queue, "SELECT estimate FROM usage_jobs WHERE ended_at IS NULL ORDER BY id LIMIT 1"
        )
        return placed, float(json.loads(str(raw_estimate))["seven_day"])

    (tmp_path / "expired").mkdir()
    expired_placed, expired_estimate = run_case("expired", NOW - 30 * DAY - 1)
    assert expired_estimate == pytest.approx(usage_readings.DEFAULT_COST)
    assert expired_placed == [("box", "claude-a"), ("box", "claude-a")]

    (tmp_path / "boundary").mkdir()
    boundary_placed, boundary_estimate = run_case("boundary", NOW - 30 * DAY)
    assert boundary_estimate == pytest.approx(0.12)
    assert boundary_placed == [("box", "claude-a"), ("box", "claude-b")]

    (tmp_path / "fallback").mkdir()
    _, queue, _ = build(tmp_path / "fallback", [NOW], ONE_ACCOUNT)
    for i in range(4):
        seed_ended_run(
            queue, job_id=f"exact-{i}", account="claude-a", harness="claude", action="build",
            project="owner/repo", window="seven_day", cost=0.04,
        )
    seed_ended_run(
        queue, job_id="expired-exact", account="claude-a", harness="claude", action="build",
        project="owner/repo", window="seven_day", cost=0.90,
        started_at=NOW - 30 * DAY - 61, ended_at=NOW - 30 * DAY - 1,
    )
    for i in range(5):
        seed_ended_run(
            queue, job_id=f"broader-{i}", account="claude-a", harness="claude", action="build",
            project="owner/other", window="seven_day", cost=0.06,
        )
    with queue.connect() as connection:
        cost = usage_readings.estimate(
            connection, account="claude-a", harness="claude", action="build",
            project="owner/repo", window="seven_day", now=NOW,
        )
    assert cost.bucket == "account,harness,action"
    assert cost.samples == 9
    assert cost.value == pytest.approx(0.06)
    assert rows(queue, "SELECT COUNT(*) FROM usage_jobs") == [(10,)], "estimate stays read-only"


def wide_history(queue: SQLiteJobQueue, account: str) -> usage_readings.Cost:
    for i, cost in enumerate((0.01, 0.01, 0.02, 0.02, 0.10)):
        seed_ended_run(
            queue, job_id=f"wide-{i}", account=account, harness="claude", action="build", project="owner/repo",
            window="seven_day", cost=cost, started_at=NOW - 60 - (5 - i) * 600,
        )
    with queue.connect() as connection:
        return usage_readings.estimate(
            connection, account=account, harness="claude", action="build", project="owner/repo", window="seven_day"
        )


def test_estimate_p90_and_duration_and_live_runs(tmp_path: Path) -> None:
    pool, queue, config = build(tmp_path, [NOW], ONE_ACCOUNT)
    cost = wide_history(queue, "claude-a")
    assert (cost.value, cost.p90, cost.seconds_p75) == (0.02, 0.10, 2400)
    resets = {"seven_day": int(NOW + DAY)}
    observe_windows(queue, "claude-a", {"seven_day": 0.10}, NOW, resets)
    job = start(pool, queue, "live")
    assert rows(queue, "SELECT expected_seconds FROM usage_jobs WHERE job_id = ?", job) == [(2400,)]
    observe_windows(queue, "claude-a", {"seven_day": 0.11}, NOW + 60, resets)
    with queue.connect() as connection:
        loads = account_loads(connection, config, NOW + 60)
        assert loads.windows["claude-a"] == {"seven_day": device_pool.WindowHeadroom(0.89, resets["seven_day"])}
        assert loads.live_runs == usage_readings.live_runs(connection)
        (run,) = loads.live_runs["claude-a"]
        assert (run.job_id, run.kind, run.account, run.started_at, run.expected_seconds) == (
            job, "device", "claude-a", NOW, 2400,
        )
        assert run.remaining == pytest.approx({"five_hour": 0.02, "seven_day": 0.01})
        assert loads.committed["claude-a"] == run.remaining
        connection.execute("UPDATE usage_jobs SET expected_seconds = 0 WHERE job_id = ?", (job,))
        assert usage_readings.live_runs(connection)["claude-a"][0].expected_seconds == 3600


def forecast_pool(
    tmp_path: Path, count: int, now: list[float] | None = None
) -> tuple[DevicePool, SQLiteJobQueue, MachinesConfig, list[str]]:
    machines = TWO_ON_BOX.replace("claude-a", "claude-default").replace("id: claude-b", "id: claude-max-2")
    pool, queue, config = build(tmp_path, [NOW] if now is None else now, machines)
    week(queue, "claude-default", 0.10, 2.6 * HOUR, at=NOW - 120)
    jobs = [start(pool, queue, f"live-{i}") for i in range(count)]
    week(queue, "claude-default", 0.94, 2.6 * HOUR)
    week(queue, "claude-max-2", 0.50, 30.6 * HOUR)
    return pool, queue, config, jobs


def test_forecast_rejects_full_account_and_handles_split_margin_and_unread(tmp_path: Path) -> None:
    pool, queue, config, jobs = forecast_pool(tmp_path, 3)
    account = "claude-default"
    costs = {w: usage_readings.Cost(0.02, 0, "default") for w in usage_readings.WINDOWS}
    for expected_room in (-0.0225, -0.0025):
        with queue.connect() as connection:
            loads = account_loads(connection, config, NOW)
        full = device_pool.forecast(loads, account, costs, NOW)
        assert not full.admissible and full.binding_window == "seven_day" and full.room == expected_room
        assert account not in loads.held and account not in loads.closed
        assert device_pool.forecast(loads, "claude-max-2", costs, NOW).admissible
        assert pool.release(jobs.pop(), owner="claude")

    with queue.connect() as connection:
        loads = account_loads(connection, config, NOW)
    assert device_pool.forecast(loads, account, costs, NOW).admissible
    wide = {**costs, "seven_day": wide_history(queue, account)}
    spread = device_pool.forecast(loads, account, wide, NOW)
    assert spread.windows["seven_day"].margin == pytest.approx(0.08 * 0.25)
    assert spread.room == 0 and spread.admissible
    week(queue, account, 0.94, DAY, at=NOW - 30)
    with queue.connect() as connection:
        loads = account_loads(connection, config, NOW)
    assert device_pool.forecast(loads, account, costs, NOW).admissible
    assert not device_pool.forecast(loads, account, wide, NOW).admissible

    week(queue, account, 0.60, 7 * DAY, five_hour=(0.97, 4 * HOUR), at=NOW)
    with queue.connect() as connection:
        loads = account_loads(connection, config, NOW)
    tight = device_pool.forecast(loads, account, costs, NOW)
    assert tight.binding_window == "five_hour" and not tight.admissible
    assert tight.windows["seven_day"].admissible
    unread = device_pool.forecast(loads, "unread", costs, NOW)
    assert set(unread.windows) == {"seven_day"}
    assert unread.windows["seven_day"].headroom == UNREAD_HEADROOM
    assert unread.windows["seven_day"].resets_in == 7 * DAY


def test_forecast_admits_when_room_remains_and_splits_near_reset(tmp_path: Path) -> None:
    _, queue, config, (job,) = forecast_pool(tmp_path, 1)
    account = "claude-default"
    costs = {w: usage_readings.Cost(0.02, 0, "default") for w in usage_readings.WINDOWS}
    with queue.connect() as connection:
        loads = account_loads(connection, config, NOW)
    fits = device_pool.forecast(loads, account, costs, NOW)
    assert fits.admissible and fits.room == 0.0175
    week(queue, account, 0.98, 900, at=NOW)
    with queue.connect() as connection:
        connection.execute(
            "UPDATE usage_jobs SET estimate = ?, started_at = ?, expected_seconds = ? WHERE job_id = ?",
            (json.dumps({"seven_day": 0.04}), NOW - 1800, 5400, job),
        )
        loads = account_loads(connection, config, NOW)
    near = device_pool.forecast(loads, account, costs, NOW)
    window = near.windows["seven_day"]
    assert near.admissible and near.room == 0.0025
    assert window.committed == pytest.approx(0.01)
    assert window.job_before == pytest.approx(0.005)
    assert window.job_after == pytest.approx(0.015)
    assert window.margin == pytest.approx(0.0025)
    week(queue, account, 0.98, 4200, at=NOW + 3900)
    with queue.connect() as connection:
        loads = account_loads(connection, config, NOW + 3900)
    overdue = device_pool.forecast(loads, account, costs, NOW + 3900)
    assert overdue.windows["seven_day"].committed == pytest.approx(0.02)
    assert not overdue.admissible


def seed_costs(queue: SQLiteJobQueue, account: str, *costs: float, project: str = "owner/repo") -> None:
    for i, cost in enumerate(costs):
        seed_ended_run(
            queue, job_id=f"{project}-{i}", account=account, harness="claude", action="build", project=project,
            window="seven_day", cost=cost,
        )


def set_remaining(queue: SQLiteJobQueue, jobs: list[str], cost: float) -> None:
    with queue.connect() as connection:
        connection.executemany(
            "UPDATE usage_jobs SET estimate = ? WHERE job_id = ?",
            [(json.dumps({"seven_day": cost}), job) for job in jobs],
        )


def loads_now(queue: SQLiteJobQueue, config: MachinesConfig) -> device_pool.AccountLoads:
    with queue.connect() as connection:
        return account_loads(connection, config, NOW)


@pytest.mark.parametrize("running", [2, 3])
def test_a_low_account_whose_running_jobs_use_its_rest_sends_the_next_job_to_the_roomy_account(
    tmp_path: Path, running: int
) -> None:
    pool, queue, config, _ = forecast_pool(tmp_path, running)

    assert claims(pool, queue, 1) == [("box", "claude-max-2")]
    loads = loads_now(queue, config)
    assert "claude-default" not in loads.held | loads.closed


@pytest.mark.parametrize("lost_on_box", [False, True], ids=["first try", "retry after a dropped device"])
def test_the_forecast_overrides_the_burn_rate_leader_until_capacity_frees(tmp_path: Path, lost_on_box: bool) -> None:
    pool, queue, config, jobs = forecast_pool(tmp_path, 2)
    set_remaining(queue, jobs, 0.008)
    seed_costs(queue, "claude-default", *[0.045] * 5)
    loads = loads_now(queue, config)
    assert loads.score_of("claude-default") > loads.score_of("claude-max-2")

    job = queue.enqueue(JobRequest("owner/repo", "next", "build", "claude", "go-next", 5400), dedupe_key="next").id
    if lost_on_box:
        with queue.connect() as connection:
            _ensure_job_events(connection)
            connection.execute(
                "INSERT INTO job_events(job_id, repo, ticket_id, action, recipient, event, detail, recorded_at)"
                " VALUES (?, 'owner/repo', 'next', 'build', 'claude', 'link-drop', 'box: link lost', ?)",
                (job, NOW),
            )
    claimed = pool.claim("claude")
    assert claimed is not None
    assert claimed[1].account == "claude-max-2", "0.016 running and 0.045 next is over 0.06"
    (decision,) = decisions(queue, job)
    assert reasons(decision) == {"claude-default": "forecast-full", "claude-max-2": "chosen"}
    loads = loads_now(queue, config)
    assert "claude-default" not in loads.held | loads.closed

    assert pool.release(jobs.pop(), owner="claude")
    assert claims(pool, queue, 1) == [("box", "claude-default")]


def test_a_job_no_account_can_fit_stays_queued_while_a_smaller_one_runs(tmp_path: Path) -> None:
    pool, queue, config, jobs = forecast_pool(tmp_path, 2)
    week(queue, "claude-max-2", 1.0, 30.6 * HOUR, at=NOW - 30)
    seed_costs(queue, "claude-default", *[0.02] * 5)
    seed_costs(queue, "claude-default", *[0.002] * 5, project="owner/small")
    waiting = queue.enqueue(
        JobRequest("owner/repo", "waits", "build", "claude", "go-waits", 5400), dedupe_key="waits"
    ).id

    assert pool.claim("claude") is None
    assert rows(queue, "SELECT state FROM jobs WHERE id = ?", waiting) == [("queued",)]
    loads = loads_now(queue, config)
    assert "claude-default" not in loads.held | loads.closed

    small = start(pool, queue, "small", repo="owner/small")
    assert small != waiting
    for job in (small, jobs.pop()):
        assert pool.release(job, owner="claude")
    claimed = pool.claim("claude")
    assert claimed is not None and (claimed[0].id, claimed[1].account) == (waiting, "claude-default")


def test_a_forecast_full_job_stays_queued_past_its_timeout_and_is_placed_once_an_account_frees(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, config, live = forecast_pool(tmp_path, 2, now)
    week(queue, "claude-max-2", 1.0, 30.6 * HOUR, at=NOW - 30)
    waiting = queue.enqueue(
        JobRequest("owner/repo", "waits", "build", "claude", "go-waits", 600), dedupe_key="waits"
    ).id
    dispatcher = Dispatcher(
        queue.path,
        queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(),
        grok_delivery=FakeGrokDelivery(),
        devices=SimpleNamespace(config=config, pool=pool, reconcile=lambda *_: None),
    )
    for seconds in range(60, 1201, 60):
        now[0] = NOW + seconds
        for job_id in live:
            queue.heartbeat(job_id, owner="claude")
        assert pool.claim("claude") is None
        dispatcher.reconcile_jobs()
        assert rows(queue, "SELECT state, recipient FROM jobs WHERE id = ?", waiting) == [("queued", "claude")]

    assert rows(queue, "SELECT COUNT(*) FROM jobs") == [(3,)], "no failover job"
    with queue.connect() as connection:
        loads = account_loads(connection, config, now[0])
        blocked = device_pool.placement_blocked(connection, now[0], config, None)
        assert "claude-default" not in loads.held | loads.closed
        assert device_pool.harness_placeable(
            connection, config, blocked, loads, pool.used(), "claude", now[0], refused=()
        )

    assert pool.release(live.pop(), owner="claude")
    claimed = pool.claim("claude")
    assert claimed is not None and (claimed[0].id, claimed[1].account) == (waiting, "claude-default")


def test_two_concurrent_claims_cannot_both_reserve_the_last_headroom(tmp_path: Path) -> None:
    pool, queue, config, live = forecast_pool(tmp_path, 1)
    week(queue, "claude-max-2", 1.0, 30.6 * HOUR, at=NOW - 30)
    for name in ("one", "two"):
        queue.enqueue(JobRequest("owner/repo", name, "build", "claude", f"go-{name}", 5400), dedupe_key=name)
    pools = [DevicePool(SQLiteJobQueue(queue.path, clock=lambda: NOW), config) for _ in range(2)]
    barrier = threading.Barrier(2)

    def claim(rival: DevicePool):
        barrier.wait()
        return rival.claim("claude")

    with ThreadPoolExecutor(max_workers=2) as executor:
        placed = [result for result in executor.map(claim, pools) if result is not None]

    ((job, placement),) = placed
    assert placement.account == "claude-default"
    assert pool.used() == {"box": 2}, "six of its eight slots are free, so only the headroom ran out"
    assert rows(queue, "SELECT COUNT(*) FROM jobs WHERE state = 'queued'") == [(1,)]
    assert {row[0] for row in rows(queue, "SELECT job_id FROM usage_jobs")} == {*live, job.id}


@pytest.mark.parametrize("remaining", [None, 0.01], ids=["nothing running", "one job nearly done"])
def test_a_low_account_with_room_for_one_more_job_still_gets_it(tmp_path: Path, remaining: float | None) -> None:
    pool, queue, _, jobs = forecast_pool(tmp_path, 0 if remaining is None else 1)
    if remaining is not None:
        set_remaining(queue, jobs, remaining)

    assert claims(pool, queue, 1) == [("box", "claude-default")]


def test_the_4538_case_is_unchanged_under_pacing(tmp_path: Path) -> None:
    pool, queue, _ = build(tmp_path, [NOW])
    week(queue, "claude-a", 0.0, 7 * DAY)
    week(queue, "claude-b", 0.72, DAY)
    seed_costs(queue, "claude-b", 0.02, 0.03, 0.03, 0.04, 0.05)

    assert claims(pool, queue, 1) == [("box", "claude-b")]


def decisions(queue: SQLiteJobQueue, job: str) -> list[dict]:
    with queue.connect() as connection:
        found = connection.execute("SELECT * FROM placement_decisions WHERE job_id = ? ORDER BY id", (job,))
        return [{**dict(row), "candidates": json.loads(row["candidates"])} for row in found]


def reasons(decision: dict) -> dict[str, str]:
    return {item["account"]: item["reason"] for item in decision["candidates"]}


def test_every_placement_decision_is_recorded_including_a_wait(tmp_path: Path) -> None:
    now = [NOW]
    pool, queue, config, live = forecast_pool(tmp_path, 3, now)
    roomy = loads_now(queue, config).score_of("claude-max-2")
    placed = start(pool, queue, "placed")

    (row,) = decisions(queue, placed)
    assert (row["outcome"], row["chosen_account"], row["chosen_device"]) == ("placed", "claude-max-2", "box")
    assert (row["harness"], row["action"], row["project"]) == ("claude", "build", "owner/repo")
    chosen, full = row["candidates"]
    assert (full["account"], full["rank"], full["score"], full["device"]) == ("claude-default", 2, 0, "box")
    assert (full["reason"], full["admitted"]) == ("forecast-full", False)
    assert (full["binding_window"], full["room"]) == ("seven_day", -0.0225)
    assert full["windows"]["seven_day"] == {
        "headroom": 0.06, "resets_in": 2.6 * HOUR, "committed": 0.06, "job_before": 0.02, "job_after": 0,
        "margin": 0.0025, "room": -0.0225,
    }
    assert full["cost"]["seven_day"] == {
        "p75": 0.02, "p90": 0.02, "seconds_p75": 3600, "samples": 0, "bucket": "default",
    }
    assert (chosen["account"], chosen["reason"], chosen["admitted"]) == ("claude-max-2", "chosen", True)
    assert chosen["windows"]["seven_day"]["headroom"] == 0.5
    assert (chosen["rank"], chosen["score"]) == (1, roomy)

    week(queue, "claude-max-2", 0.98, 30.6 * HOUR, at=NOW - 30)
    waiting = queue.enqueue(JobRequest("owner/repo", "waits", "build", "claude", "go-waits", 5400), dedupe_key="w").id
    for seconds, repeats in ((0, 1), (1, 1), (30, 2)):
        now[0] = NOW + seconds
        assert pool.claim("claude") is None
        (row,) = decisions(queue, waiting)
        assert (row["outcome"], row["chosen_account"], row["chosen_device"]) == ("waiting", None, None)
        assert reasons(row) == {"claude-default": "forecast-full", "claude-max-2": "forecast-full"}
        assert row["repeats"] == repeats, f"an unchanged wait at {seconds}s"
    assert (row["decided_at"], row["seen_at"]) == (NOW, NOW + 30)

    for account in ("claude-default", "claude-max-2"):
        week(queue, account, 1.0, 30.6 * HOUR, at=NOW + 30)
    assert pool.claim("claude") is None
    assert [reasons(row) for row in decisions(queue, waiting)[1:]] == [
        {"claude-default": "held", "claude-max-2": "held"}
    ]

    week(queue, "claude-max-2", 0.1, 30.6 * HOUR, at=NOW + 31)
    now[0] = NOW + 31
    assert pool.claim("claude") is not None
    assert [row["outcome"] for row in decisions(queue, waiting)] == ["waiting", "waiting", "placed"]
    stored = rows(queue, "SELECT * FROM placement_decisions")
    assert stored and "@" not in repr(stored)


def test_a_decision_names_why_each_other_account_was_passed_over(tmp_path: Path) -> None:
    others = ("below", "paused", "out", "elsewhere")
    pool, queue, _ = build(
        tmp_path,
        [NOW],
        "accounts:\n"
        "  - {id: claude-a, harness: claude}\n"
        "  - {id: below, harness: claude, signed_in_on: [box]}\n"
        "  - {id: paused, harness: claude, signed_in_on: [box], paused: true}\n"
        "  - {id: out, harness: claude, signed_in_on: [box]}\n"
        "  - {id: elsewhere, harness: claude}\n"
        "devices:\n" + local(8, "{claude: {bot: claude-bot, account: claude-a}}")
        + remote("far", 1, "{claude: {bot: claude-bot, account: elsewhere}}"),
    )
    pool.pins = lambda: {"owner/repo": frozenset({"box"})}
    week(queue, "claude-a", 0.1, DAY)
    for account in others:
        week(queue, account, 0.5, 6 * DAY)
    with queue.connect() as connection:
        account_doctor.hold(connection, "out", "box", "runtime", "signed out", NOW)

    (row,) = decisions(queue, start(pool, queue, "next"))

    assert reasons(row) == {
        "claude-a": "chosen", "below": "admitted-ranked-below", "paused": "closed", "out": "signed-out",
        "elsewhere": "no-free-pair",
    }
    assert [item["account"] for item in row["candidates"] if item["admitted"]] == ["claude-a", "below"]


def test_a_database_from_before_decisions_gains_the_table(tmp_path: Path) -> None:
    _, queue, config = build(tmp_path, [NOW])
    rows(queue, "DROP TABLE placement_decisions")

    assert decisions(queue, start(DevicePool(queue, config), queue, "next"))


def test_placement_decisions_are_pruned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [NOW]
    pool, queue, _ = build(tmp_path, now)
    old = start(pool, queue, "old")
    now[0] = NOW + device_pool.DECISION_RETENTION_SECONDS + 1
    recent = [start(pool, queue, "recent-0")]
    assert not decisions(queue, old) and decisions(queue, recent[0])

    monkeypatch.setattr(device_pool, "DECISION_ROWS_MAX", 2)
    recent += [start(pool, queue, f"recent-{i}") for i in (1, 2)]
    assert rows(queue, "SELECT job_id FROM placement_decisions ORDER BY id") == [(job,) for job in recent[1:]]


CRM, OTHER_QA = "aut0-crm-qa", "other-qa"
CLAUDE, CURSOR = "claude-cloud", "cursor-cloud"


def qa_row(queue: SQLiteJobQueue, lane: str, account: str, state: str) -> None:
    with queue.connect() as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS qa_lanes (lane_id TEXT, job_id TEXT, state TEXT)")
        connection.execute("INSERT INTO qa_lanes VALUES (?, 'qa-job', ?)", (lane, state))
        usage_readings.record_job_start(
            connection, job_id=lane, kind="qa", account=account, harness="claude", action="qa",
            project="owner/repo", started_at=NOW, estimate={"five_hour": 0.03, "seven_day": 0.03},
        )


def test_qa_pool_uses_the_same_forecast_as_device_placement(tmp_path: Path) -> None:
    pool, queue, config, jobs = forecast_pool(tmp_path, 1)
    set_remaining(queue, jobs, 0.008)
    names = ("claude-default", "claude-max-2")
    reader = qa_cloud.db_account_reader(queue, lambda: config)

    def order() -> list[str]:
        targets = [qa_runners.AccountTarget(name, name) for name in names]
        return [target.account for target in AccountPool(targets, reader, "owner/repo").plan().order]

    def admissible() -> dict[str, bool]:
        states = reader(names, "owner/repo")
        with queue.connect() as connection:
            loads = account_loads(connection, config, NOW)
            for name in names:
                costs = {
                    w: usage_readings.estimate(
                        connection, account=name, harness="claude", action="qa", project="owner/repo", window=w, now=NOW
                    )
                    for w in usage_readings.WINDOWS
                }
                assert states[name].admissible == device_pool.forecast(loads, name, costs, NOW).admissible
        assert states["claude-default"].eligible and not states["claude-default"].limited
        return {name: state.admissible for name, state in states.items()}

    assert admissible() == {"claude-default": True, "claude-max-2": True}
    assert order() == ["claude-default", "claude-max-2"], "the burn-rate order stands while both fit"

    qa_row(queue, "lane-1", "claude-default", "launching")
    qa_row(queue, "lane-2", "claude-max-2", "running")
    loads = loads_now(queue, config)
    assert loads.committed["claude-default"]["seven_day"] == pytest.approx(0.038), "one device job and one QA lane"
    assert loads.committed["claude-max-2"]["seven_day"] == pytest.approx(0.03)
    assert admissible() == {"claude-default": False, "claude-max-2": True}
    assert order() == ["claude-max-2"]
    assert all(state.admissible for state in reader(names).values()), "no project, no pacing"
    assert claims(pool, queue, 1) == [("box", "claude-max-2")], "a device claim counts the QA lane too"

    with queue.connect() as connection:
        connection.execute("UPDATE qa_lanes SET state = 'reported' WHERE lane_id = 'lane-1'")
        usage_readings.sweep_ended_jobs(connection, NOW + 60)
    assert rows(queue, "SELECT job_id FROM usage_jobs WHERE kind = 'qa' AND ended_at IS NULL") == [("lane-2",)]
    assert order() == ["claude-default", "claude-max-2"]


@pytest.mark.parametrize(
    ("states", "error"),
    [
        ({"a": {"admissible": False}}, ForecastFull),
        ({"a": {"admissible": False}, "b": {"limited": True}}, ForecastFull),
        ({"a": {"admissible": False, "limited": True}}, ForecastFull),
        ({"a": {"limited": True}}, UsageLimit),
        ({"a": {"admissible": False, "paused": True}}, LaunchFailed),
    ],
)
def test_qa_pool_says_why_no_account_took_the_job(states: dict[str, dict[str, bool]], error: type[Exception]) -> None:
    targets = [qa_runners.AccountTarget(name, name) for name in states]
    pool = AccountPool(
        targets, lambda accounts, project=None: {name: AccountState(**states[name]) for name in accounts}, "owner/repo"
    )
    with pytest.raises(error) as raised:
        pool.launch(lambda target: pytest.fail(f"launched on {target.account}"))
    assert type(raised.value) is error


class CrmLab:
    def __init__(
        self, tmp_path: Path, used: float, *, lanes: int = 1, backup: bool = False, cap: int = 10,
        ssh: bool = False, shared_dir_over_ssh: bool = False,
    ) -> None:
        self.tmp_path = tmp_path
        (tmp_path / "pool").mkdir()
        _, _, self.machines = build(
            tmp_path / "pool", [NOW],
            TWO_ON_BOX.replace("claude-a", "claude-default").replace("id: claude-b", "id: claude-max-2"),
        )
        self.lab = Lab(
            tmp_path / "lab", lanes=lanes, cap=cap, runners=(CLAUDE, CURSOR) if backup else (CLAUDE,),
            shares_usage_with={CLAUDE: "claude"},
        )
        self.lab.silent.add((0, 1))
        self.queue = self.lab.run.queue
        with self.queue.connect() as connection:
            usage_readings.ensure_history_tables(connection)
        self.lab.run.now[0] = NOW
        home = tmp_path / "claude-default"
        home.mkdir()
        self.home = str(home)
        states = qa_cloud.db_account_reader(self.queue, lambda: self.machines)
        if ssh or shared_dir_over_ssh:
            transport, self.cli = _bot_transport(tmp_path)
            runner = _ssh_runner(tmp_path, transport, environments={CRM: (
                qa_runners.AccountTarget("claude-default", "ccpool_default"),
                qa_runners.AccountTarget("claude-max-2", "ccpool_max2"),
            ) if shared_dir_over_ssh else (qa_runners.AccountTarget("claude-default", self.home),)})
            runner._account_states = states
        else:
            runner, self.cli = _runner(
                tmp_path,
                environments={
                    CRM: (qa_runners.AccountTarget("claude-default", self.home),),
                    OTHER_QA: (qa_runners.AccountTarget("claude-max-2", str(tmp_path / "claude-max-2")),),
                },
                account_states=states,
            )
        self.runner = _runner_ignoring_synthetic_commits(runner)
        self.lab.fakes[CLAUDE] = self.runner
        self.lab.worker = self.new_worker()
        self.read(used, at=NOW - 60)
        week(self.queue, "claude-max-2", 0.10, 30.6 * HOUR)

    def new_worker(self) -> qa_cloud.QaWorker:
        worker = self.lab.new_worker()
        worker.pool_machines = lambda: self.machines
        worker.serving = qa_cloud.serving_accounts_for({CLAUDE: self.runner})
        base = self.lab.run.thread.base.factory
        assert base.qa is not None
        qa = base.qa

        def factory(repo: str) -> object:
            environment = OTHER_QA if repo.lower() == OTHER else CRM
            return replace(base, qa=replace(qa, runners=tuple(
                replace(item, environment=environment) if item.name == CLAUDE else item for item in qa.runners
            )))

        worker.factory = factory
        return worker

    def restart(self) -> None:
        self.runner = _runner_ignoring_synthetic_commits(_fresh(self.runner))
        self.lab.fakes[CLAUDE] = self.runner
        self.lab.worker = self.new_worker()

    def crash_before_the_commitment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def crash(*args: object) -> None:
            raise SystemExit

        with monkeypatch.context() as patch:
            patch.setattr(qa_cloud, "_commit_usage", crash)
            with pytest.raises(SystemExit):
                self.lab.tick()

    def forget_accounts(self) -> None:
        """Leave the launch records as a worker from before accounts were recorded wrote them."""
        for marker in (*self.tmp_path.glob("work/lanes/*.json"), *self.tmp_path.glob("work/sessions/*.json")):
            record = json.loads(marker.read_text(encoding="utf-8"))
            assert record.pop("account")
            marker.write_text(json.dumps(record), encoding="utf-8")

    def charged(self) -> list[tuple[object, ...]]:
        return rows(self.queue, "SELECT l.slice, l.state, u.account FROM qa_lanes l "
                                "LEFT JOIN usage_jobs u ON u.job_id = l.lane_id ORDER BY l.job_id, l.slice")

    def read(self, used: float, at: float | None = None) -> None:
        week(self.queue, "claude-default", used, 2.6 * HOUR, at=self.lab.run.now[0] if at is None else at)

    def launches(self) -> list[str | None]:
        return _launch_accounts(self.cli)

    def job(self, job: str) -> tuple[object, ...]:
        return rows(self.queue, "SELECT state, attempt FROM jobs WHERE id = ?", job)[0]

    def events(self, job: str, event: str) -> list[object]:
        return [d for (d,) in rows(
            self.queue, "SELECT detail FROM job_events WHERE job_id = ? AND event = ? ORDER BY id", job, event
        )]

    def assert_nothing_backed_off(self, posted: int = 0) -> None:
        assert rows(self.queue, "SELECT runner FROM qa_runner_backoff") == []
        assert self.lab.worker._usage_limited_until == {}
        assert len(self.lab.posted) == posted
        with self.queue.connect() as connection:
            now = self.lab.run.now[0]
            assert lane_limit.account_limits(connection, now) == {}
        assert not getattr(self.lab.fakes[CURSOR], "launched")


def test_crm_qa_pinned_to_claude_default_launches_when_it_fits(tmp_path: Path) -> None:
    crm = CrmLab(tmp_path, 0.94)
    job = crm.lab.enqueue(ids=1)

    crm.lab.tick()

    assert crm.launches() == [crm.home]
    [(lane, state)] = rows(crm.queue, "SELECT lane_id, state FROM qa_lanes WHERE job_id = ?", job)
    assert state == "running"
    assert crm.runner._by_lane[str(lane)].served_account == "claude-default"
    [(project, repo)] = rows(crm.queue, "SELECT u.project, lower(j.repo) FROM usage_jobs u, jobs j WHERE j.id = ?", job)
    assert project == repo
    assert rows(
        crm.queue, "SELECT job_id, kind, account, harness, action, started_at, ended_at, estimate FROM usage_jobs"
    ) == [(lane, "qa", "claude-default", "claude", "qa", NOW, None, '{"five_hour": 0.02, "seven_day": 0.02}')]
    with crm.queue.connect() as connection:
        committed = account_loads(connection, crm.machines, NOW).committed
    assert committed["claude-default"]["seven_day"] == pytest.approx(0.02)


@pytest.mark.parametrize("used", [0.98, 1.0], ids=["nearly full", "nothing left"])
@pytest.mark.parametrize("policy", ["single", "ordered backup", "weighted"])
def test_crm_qa_pinned_to_claude_default_waits_without_failing_or_switching_when_full(
    tmp_path: Path, policy: str, used: float
) -> None:
    crm = CrmLab(tmp_path, used, backup=policy != "single")
    assignment = None
    if policy == "weighted":
        assignment = {
            "selected": {"runner": CLAUDE, "environment": CRM, "model": None},
            "fallbacks": [{"runner": CURSOR, "environment": "full-stack", "model": None}],
        }
    job = crm.lab.enqueue(ids=1, assignment=assignment)

    crm.lab.tick(5)

    assert crm.job(job) == ("queued", 1)
    assert rows(crm.queue, "SELECT COUNT(*) FROM qa_lanes") == [(0,)]
    assert crm.launches() == []
    if assignment is None:
        assert crm.events(job, "qa-yielded") == ["claude: every QA account's usage forecast is full until its reset"]
    else:
        assert [json.loads(str(detail))["reasons"] for detail in crm.events(job, "qa-unserved")] == [{CLAUDE: "paused"}]
    crm.assert_nothing_backed_off()
    with crm.queue.connect() as connection:
        loads = account_loads(connection, crm.machines, NOW)
    assert ("claude-default" in loads.held) == (used == 1.0), "the forecast itself holds no account"
    with pytest.raises(ForecastFull):
        crm.runner.launch(_lane(repo="owner/repo", environment=CRM))
    assert crm.launches() == []

    crm.read(0.90)
    crm.lab.tick()
    assert crm.launches() == [crm.home]
    assert crm.job(job) == ("running", 1)


@pytest.mark.parametrize("stage", ["before launch", "at launch"])
def test_crm_qa_pinned_to_claude_default_requeues_when_it_fills_after_the_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    crm = CrmLab(tmp_path, 0.94)
    job = crm.lab.enqueue(ids=1)
    worker = crm.lab.worker
    check = worker._pool_unavailable
    checks = {"before launch": 1, "at launch": 2}[stage]

    def fills_after(*args: object) -> object:
        nonlocal checks
        found = check(*args)
        checks -= 1
        if checks == 0:
            crm.read(0.98)
        return found

    monkeypatch.setattr(worker, "_pool_unavailable", fills_after)
    crm.lab.tick(3)

    assert crm.job(job) == ("queued", 1)
    assert crm.events(job, "qa-requeued") == ["claude-cloud:ForecastFull"]
    assert rows(crm.queue, "SELECT COUNT(*) FROM qa_lanes") == [(0,)]
    assert crm.launches() == []
    crm.assert_nothing_backed_off()
    crm.read(0.90)
    crm.lab.tick()
    assert crm.launches() == [crm.home]


@pytest.mark.parametrize("race", [False, True], ids=["pre-check", "at launch"])
def test_crm_qa_pinned_to_claude_default_defers_a_later_lane_when_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: bool
) -> None:
    crm = CrmLab(tmp_path, 0.96, lanes=2)
    if race:
        monkeypatch.setattr(crm.lab.worker, "_pool_unavailable", lambda *args: None)
    job = crm.lab.enqueue(ids=2)

    crm.lab.tick(3)

    lanes = "SELECT slice, state, launch_called_at IS NULL FROM qa_lanes WHERE job_id = ? ORDER BY slice"
    assert len(crm.launches()) == 1
    first, second = rows(crm.queue, lanes, job)
    assert first[1] == "running" and second == (1, "launching", 1), "the first lane's commitment fills the account"
    assert crm.job(job) == ("running", 1)

    crm.read(1.0)
    crm.lab.silent.clear()
    crm.lab.tick(40)

    first, second = rows(crm.queue, lanes, job)
    assert first[1] == "reported" and second == (1, "launching", 1)
    assert crm.job(job) == ("running", 1)
    crm.assert_nothing_backed_off()

    crm.read(0.90)
    crm.lab.tick()
    assert crm.launches() == [crm.home] * 2


@pytest.mark.parametrize(
    ("ssh", "lost"),
    [
        (False, ()), (False, ("lanes",)), (False, ("sessions",)),
        (True, ()), (True, ("lanes",)), (True, ("sessions",)), (True, ("lanes", "sessions")),
    ],
)
def test_a_lane_adopted_after_a_restart_counts_before_the_next_pick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ssh: bool, lost: tuple[str, ...]
) -> None:
    crm = CrmLab(tmp_path, 0.96, lanes=2, shared_dir_over_ssh=ssh)
    if ssh:
        week(crm.queue, "claude-max-2", 1.0, 100 * HOUR, at=NOW)
    crm.lab.silent.add((1, 1))
    crm.lab.enqueue(ids=2)
    crm.crash_before_the_commitment(monkeypatch)
    for folder in lost:
        [marker] = (tmp_path / "work" / folder).glob("*.json")
        marker.unlink()
    crm.restart()

    crm.lab.tick(3)

    assert len(_calls(crm.cli)) == 1
    assert crm.charged() == [(0, "running", "claude-default"), (1, "launching", None)]

    crm.read(0.90)
    crm.lab.tick()
    assert crm.charged() == [(0, "running", "claude-default"), (1, "running", "claude-default")]


@pytest.mark.parametrize("ssh", [False, True], ids=["local", "ssh"])
@pytest.mark.parametrize("lost", [None, "lanes", "sessions"])
@pytest.mark.parametrize("accepted", [False, True], ids=["launched", "accepted"])
def test_a_lane_from_before_accounts_were_recorded_counts_after_an_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ssh: bool, lost: str | None, accepted: bool
) -> None:
    crm = CrmLab(tmp_path, 0.96, lanes=2, ssh=ssh)
    crm.lab.silent.add((1, 1))
    crm.lab.enqueue(ids=2)
    if accepted:
        with monkeypatch.context() as patch:
            patch.setattr(qa_cloud, "_commit_usage", lambda *args: None)
            crm.lab.tick()
        assert crm.charged() == [(0, "running", None), (1, "launching", None)]
    else:
        crm.crash_before_the_commitment(monkeypatch)
    crm.forget_accounts()
    if lost is not None:
        [marker] = (tmp_path / "work" / lost).glob("*.json")
        marker.unlink()
    crm.restart()
    crm.lab.run.now[0] += 30

    crm.lab.tick(3)

    assert len(_calls(crm.cli)) == 1
    assert crm.charged() == [(0, "running", "claude-default"), (1, "launching", None)]

    crm.read(0.90)
    crm.lab.tick()
    assert crm.charged() == [(0, "running", "claude-default"), (1, "running", "claude-default")]


def test_a_lane_from_before_accounts_were_recorded_counts_before_an_older_jobs_first_pick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crm = CrmLab(tmp_path, 0.96)
    with monkeypatch.context() as patch:
        patch.setattr(qa_cloud, "_commit_usage", lambda *args: None)
        running = crm.lab.enqueue(ids=1)
        crm.lab.tick()
    crm.forget_accounts()
    crm.restart()
    waiting = crm.lab.enqueue(ids=1, ticket="785")

    crm.lab.tick(3)

    assert len(crm.launches()) == 1
    assert crm.job(running) == ("running", 1) and crm.job(waiting) == ("queued", 1)
    crm.assert_nothing_backed_off()


def test_an_old_marker_in_a_shared_directory_names_no_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crm = CrmLab(tmp_path, 0.96, shared_dir_over_ssh=True)
    crm.lab.enqueue(ids=1)
    with monkeypatch.context() as patch:
        patch.setattr(qa_cloud, "_commit_usage", lambda *args: None)
        crm.lab.tick()
    crm.forget_accounts()
    crm.restart()

    crm.lab.tick()

    assert len(_calls(crm.cli)) == 1
    assert crm.charged() == [(0, "running", None)]


def test_a_lane_adopted_after_a_restart_counts_before_an_older_jobs_waiting_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crm = CrmLab(tmp_path, 0.96, lanes=2)
    crm.lab.silent.add((1, 1))
    older = crm.lab.enqueue(ids=2)
    crm.lab.tick(2)
    crm.read(0.94)
    crm.lab.run.now[0] += 30
    younger = crm.lab.enqueue(ids=1, ticket="785")
    with monkeypatch.context() as patch:
        launch = crm.lab.worker._launch
        patch.setattr(
            crm.lab.worker, "_launch",
            lambda job, *args: "deferred" if job.id == older else launch(job, *args),
        )
        crm.crash_before_the_commitment(monkeypatch)
    crm.restart()

    crm.lab.tick(2)

    assert len(crm.launches()) == 2
    assert rows(
        crm.queue, "SELECT l.job_id, l.state, u.account FROM qa_lanes l LEFT JOIN usage_jobs u ON u.job_id = l.lane_id "
                   "ORDER BY l.started_at, l.lane_no"
    ) == [
        (older, "running", "claude-default"), (older, "launching", None), (younger, "running", "claude-default"),
    ]


@pytest.mark.parametrize("observing", [False, True], ids=["observation off", "observation on"])
def test_fresh_ssh_lanes_charge_the_member_that_served_them(tmp_path: Path, observing: bool) -> None:
    crm = CrmLab(tmp_path, 0.96, lanes=2, shared_dir_over_ssh=True)
    crm.runner.config = replace(crm.runner.config, pool_observation=observing)
    week(crm.queue, "claude-max-2", 0.90, 100 * HOUR, at=NOW)
    crm.lab.silent.add((1, 1))
    crm.lab.enqueue(ids=2)

    crm.lab.tick(2)

    environments = [call["argv"][call["argv"].index("--environment") + 1] for call in _calls(crm.cli)]
    assert environments == ["ccpool_default", "ccpool_max2"]
    assert crm.charged() == [(0, "running", "claude-default"), (1, "running", "claude-max-2")]
    served = [launched.served_by for launched in crm.runner._by_lane.values()]
    assert len(set(served)) == 2 if observing else served == [None, None]


@pytest.mark.parametrize("race", [False, True], ids=["pre-check", "at launch"])
def test_a_forecast_wait_leaves_its_runner_slot_to_other_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: bool
) -> None:
    crm = CrmLab(tmp_path, 0.96, lanes=2, cap=1)
    crm.lab.evidence[OTHER] = crm.lab.evidence[REPO]
    if race:
        monkeypatch.setattr(crm.lab.worker, "_pool_unavailable", lambda *args: None)
    waiting = crm.lab.enqueue(ids=2)
    crm.lab.tick()
    crm.read(0.99)
    crm.lab.silent.clear()
    crm.lab.tick(8)
    lanes = "SELECT slice, state, launch_called_at IS NULL FROM qa_lanes WHERE job_id = ? ORDER BY slice"
    assert rows(crm.queue, lanes, waiting) == [(0, "reported", 0), (1, "launching", 1)]

    crm.lab.silent.add((0, 1))
    other = crm.lab.enqueue(ids=1, ticket="785", repo=OTHER)
    crm.lab.tick(3)
    assert crm.job(other) == ("running", 1) and len(crm.launches()) == 2

    crm.read(0.90)
    crm.lab.tick(3)
    assert len(crm.launches()) == 2, "the waiting lane takes a slot again before it launches"
    assert rows(crm.queue, lanes, waiting) == [(0, "reported", 0), (1, "launching", 1)]

    crm.lab.silent.clear()
    crm.lab.tick(6)
    assert crm.launches() == [crm.home, str(tmp_path / "claude-max-2"), crm.home]
    assert crm.job(other) == crm.job(waiting) == ("done", 1)
    crm.assert_nothing_backed_off(posted=2)


@pytest.mark.parametrize("limited", [False, True], ids=["first account", "fallback"])
def test_remote_crm_qa_names_the_account_that_served_the_lane(tmp_path: Path, limited: bool) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    homes = {name: str(tmp_path / f"bot-{name}") for name in ("claude-default", "claude-max-2")}
    environments = {CRM: tuple(qa_runners.AccountTarget(name, home) for name, home in homes.items())}
    runner = _ssh_runner(tmp_path, transport, environments=environments)
    if limited:
        (bot_state / "mode.json").write_text(
            json.dumps({"limited_config_dirs": [homes["claude-default"]]}), encoding="utf-8"
        )

    launched = runner.launch(_lane(environment=CRM))

    assert launched.served_account == ("claude-max-2" if limited else "claude-default")


@pytest.mark.parametrize("shared", [False, True], ids=["own directory", "shared directory"])
def test_an_older_receipt_names_its_account_only_by_an_unshared_directory(tmp_path: Path, shared: bool) -> None:
    transport, bot_state = _bot_transport(tmp_path)
    targets = ("ccpool_default", "ccpool_max2") if shared else (str(tmp_path / "bot-a"), str(tmp_path / "bot-b"))
    runner = _ssh_runner(tmp_path, transport, environments={CRM: tuple(
        qa_runners.AccountTarget(name, target) for name, target in zip(("claude-default", "claude-max-2"), targets)
    )})
    lane = _lane(environment=CRM)
    launched = runner.launch(lane)
    runner._lane_marker(lane.lane_id).unlink()
    runner._session_marker(launched.agent_id).unlink()
    [receipt] = (tmp_path / "bot-work" / "qa-claude" / "launches").glob("*.json")
    record = json.loads(receipt.read_text(encoding="utf-8"))
    assert record.pop("account") == "claude-default"
    receipt.write_text(json.dumps(record), encoding="utf-8")

    adopted = _fresh(runner).launch(lane)

    assert adopted.adopted and adopted.agent_id == launched.agent_id and len(_calls(bot_state)) == 1
    assert adopted.served_account == (None if shared else "claude-default")


def test_remote_crm_qa_never_contacts_the_bot_while_the_forecast_is_full(tmp_path: Path) -> None:
    transport, _ = _bot_transport(tmp_path)
    targets = (qa_runners.AccountTarget("claude-default", str(tmp_path / "bot-claude")),)
    runner = _ssh_runner(tmp_path, transport, environments={CRM: targets})
    seen: list[str | None] = []

    def full(accounts: Sequence[str], project: str | None = None) -> dict[str, AccountState]:
        seen.append(project)
        return {account: AccountState(admissible=False) for account in accounts}

    runner._account_states = full
    lane = _lane(environment=CRM)
    with pytest.raises(ForecastFull):
        runner.launch(lane)
    assert seen == [lane.repo] and transport.calls == []

    runner._account_states = None
    assert runner.launch(lane).served_account == "claude-default"


def test_cloud_dev_lanes_are_not_paced_by_the_qa_forecast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, queue, config, _ = forecast_pool(tmp_path, 2)
    monkeypatch.setattr(cloud_dev_command, "_machines_config", lambda *args, **kwargs: config)
    monkeypatch.setattr(cloud_dev_command, "_machines_path", lambda path: tmp_path / "machines.yml")
    runner = cloud_dev_command._load_runners(queue)[CLAUDE]

    assert isinstance(runner, ClaudeCloudRunner) and runner._account_states is not None
    assert runner._account_states(["claude-default"], "owner/repo")["claude-default"].admissible
    assert not qa_cloud.db_account_reader(queue, lambda: config)(["claude-default"], "owner/repo")[
        "claude-default"
    ].admissible
