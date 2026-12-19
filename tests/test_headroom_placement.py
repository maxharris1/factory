from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import usage_readings
from lib.device_pool import (
    PENDING_CHARGE,
    UNREAD_HEADROOM,
    UNREAD_RATE,
    DevicePool,
    account_loads,
    free_slots,
    placement_blocks,
    used_slots,
)
from lib.dispatcher import Dispatcher
from lib.machines_yml import MachinesConfig, load_machines_yml
from lib.queue import JobRequest, SQLiteJobQueue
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
