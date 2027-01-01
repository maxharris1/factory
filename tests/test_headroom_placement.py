from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import job_state, usage_readings
from lib.device_pool import (
    PENDING_CHARGE,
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
from lib.queue import JobRequest, SQLiteJobQueue, _ensure_job_events
from lib.usage_readings import parse_get_usage
from tests.test_dispatcher import TRUSTED_LOGINS, FakeGrokDelivery, FakeReviewActions
from tests.test_pair_placement import claims, local, remote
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
    pool, queue, _ = build(tmp_path, [NOW])
    read(queue, "claude-a", 0.40, NOW - 60)
    read(queue, "claude-b", 0.41, NOW - 60)
    assert claims(pool, queue, 1) == [("box", "claude-a")]

    read(queue, "claude-a", 0.40, NOW + 30)
    assert claims(pool, queue, 1) == [("box", "claude-a")], "its job started before the new reading"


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
        assert loads.score_of("claude-a") == round((UNREAD_HEADROOM - PENDING_CHARGE) / 7, 6)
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
