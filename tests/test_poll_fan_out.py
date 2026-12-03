from __future__ import annotations

import json
import random
import re
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate
from pathlib import Path

import pytest

from lib.dispatch.cycle_clock import CycleClock
from lib.dispatch.types import CIChange
from lib.feeder import FEEDER_TABLE
from lib.github_actions import GhResult
from lib.poll_source import (
    FedPulls,
    GhCacheExpiries,
    IntakeRisks,
    LivePollSource,
    PollSourceError,
    QuotaDeferred,
    RequiredGlobs,
)
from tests.test_github_quota import limited
from tests.test_live_poll import config

WALL = 1_800_000_000.0
REPO = "acme/widgets"


def source(read_workers: int = 6, **kwargs: object) -> LivePollSource:
    return LivePollSource(config(), read_workers=read_workers, wall=lambda: WALL, **kwargs)


class Peak:
    def __init__(self) -> None:
        self.live = 0
        self.peak = 0
        self.lock = threading.Lock()

    def __call__(self, item: int) -> int:
        with self.lock:
            self.live += 1
            self.peak = max(self.peak, self.live)
        time.sleep(0.02)
        with self.lock:
            self.live -= 1
        return item


@pytest.mark.parametrize(("asked", "peak"), [(None, 6), (50, 8)])
def test_pool_never_exceeds_read_workers(asked: int | None, peak: int) -> None:
    read = Peak()
    poller = LivePollSource(config()) if asked is None else source(asked)

    assert poller.fan_out(range(20), read) == list(range(20))
    assert read.peak == peak


def test_one_read_worker_runs_inline() -> None:
    assert source(1).fan_out(range(5), lambda _: threading.get_ident()) == [threading.get_ident()] * 5


def test_simulated_rtt_speedup() -> None:
    def timed(workers: int) -> float:
        began = time.monotonic()
        source(workers).fan_out(range(24), lambda _: time.sleep(0.05))
        return time.monotonic() - began

    assert timed(6) <= 0.4 * timed(1)


def emitting_run(workers: int, delays: list[float]) -> tuple[object, ...]:
    sinks: dict[str, list[object]] = {"warning": [], "error": [], "terminal": []}
    poller = source(
        workers,
        error_sink=lambda *call: sinks["error"].append(call),
        terminal_sink=lambda *call: sinks["terminal"].append(call),
    )
    poller.warning_sink = sinks["warning"].append
    clock = CycleClock(wall=lambda: WALL, monotonic=lambda: 0.0)
    poller.cycle_clock = clock

    def read(item: int) -> int:
        time.sleep(delays[item])
        poller._error(REPO, str(item), RuntimeError(f"boom {item}"))
        poller._defer(f"reason {item % 3}")
        poller.warning_sink(f"warn {item}")
        poller.error_sink(REPO, f"direct {item}", "why")
        poller.terminal_sink(REPO, str(item), "merged", None)
        lane_clock = poller.cycle_clock
        lane_clock.add_call(f"GET route{item % 4}", "billed")
        with lane_clock.source(f"timed {item % 5}"):
            pass
        lane_clock.add_source(f"source {item}", 0.25)
        lane_clock.add_deferral(f"clock {item}")
        return item * 10

    clock.start()
    with clock.phase("tracked-read"):
        results = poller.fan_out(range(len(delays)), read)
    return (
        results,
        list(poller._cycle_errors),
        list(poller._cycle_deferrals.items()),
        sinks,
        clock.end(),
    )


def test_ordering_is_input_order_under_shuffled_latency() -> None:
    sequential = emitting_run(1, [0.0] * 12)
    for seed in range(50):
        rng = random.Random(seed)
        assert emitting_run(6, [rng.uniform(0, 0.02) for _ in range(12)]) == sequential, seed


def test_a_quota_note_lands_when_it_is_observed() -> None:
    poller = source()
    clock = CycleClock(wall=lambda: WALL, monotonic=lambda: 0.0)
    poller.cycle_clock = clock

    def read(item: int) -> None:
        time.sleep(0.05 if item == 0 else 0.0)
        poller.cycle_clock.add_call("GET route", "billed")
        poller.cycle_clock.note_core(4990 - item, 5000, WALL + 600)

    clock.start()
    with clock.phase("tracked-read"):
        poller.fan_out(range(2), read)

    assert clock.end().endswith("; core 4990/5000 resets 10m")


def test_one_items_exception_leaves_siblings_and_order() -> None:
    errors: list[tuple[str, str, str]] = []
    poller = source(error_sink=lambda *call: errors.append(call))
    rng = random.Random(3)
    delays = [rng.uniform(0, 0.02) for _ in range(10)]

    def read(item: int) -> int:
        time.sleep(delays[item])
        poller._error(REPO, str(item), RuntimeError(f"seen {item}"))
        if item == 3:
            raise PollSourceError("item 3 failed")
        return item

    results = poller.fan_out(range(10), read)

    assert [r for i, r in enumerate(results) if i != 3] == [0, 1, 2, 4, 5, 6, 7, 8, 9]
    assert isinstance(results[3], PollSourceError) and str(results[3]) == "item 3 failed"
    assert [ticket for _, ticket, _ in errors] == [str(n) for n in range(10)]
    assert errors == poller._cycle_errors


class Stop(BaseException):
    pass


def test_base_exception_propagates() -> None:
    def read(item: int) -> int:
        if item == 2:
            raise Stop
        return item

    with pytest.raises(Stop):
        source().fan_out(range(10), read)


class EtagServer:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: Counter[str] = Counter()
        self.remaining = 5000

    def __call__(self, argv: list[str], timeout: float) -> GhResult:
        endpoint = argv[-1]
        with self.lock:
            n = self.calls[endpoint]
            self.calls[endpoint] += 1
            self.remaining -= 1
            remaining = self.remaining
        headers = [
            "x-ratelimit-limit: 5000",
            f"x-ratelimit-remaining: {remaining}",
            f"x-ratelimit-reset: {int(WALL + 3600)}",
        ]
        if n % 2:
            assert f'If-None-Match: "{endpoint}-{n - 1}"' in argv
            headers.append(f"date: {formatdate(WALL, usegmt=True)}")
            return GhResult(0, "\r\n".join(["HTTP/2.0 304 Not Modified", *headers]) + "\r\n\r\n", "")
        sent = WALL - 3600 if n % 3 == 0 else WALL
        headers += [f'etag: "{endpoint}-{n}"', f"date: {formatdate(sent, usegmt=True)}"]
        body = json.dumps({"endpoint": endpoint, "n": n})
        return GhResult(0, "\r\n".join(["HTTP/2.0 200 OK", *headers]) + "\r\n\r\n" + body, "")


def etag_run(workers: int) -> tuple[object, ...]:
    poller = source(workers, gh_runner=EtagServer())
    clock = CycleClock(wall=lambda: WALL, monotonic=lambda: 0.0)
    poller.cycle_clock = clock

    def read(item: int) -> list[str]:
        return [poller._gh_call(f"repos/{REPO}/issues/{item}") for _ in range(200)]

    clock.start()
    with clock.phase("tracked-read"):
        results = poller.fan_out(range(6), read)
    return results, dict(poller._etag_cache), without_core_sighting(clock.end()), dict(poller._rate_windows)


def without_core_sighting(line: str) -> str:
    return re.sub(r"; core [^;]*", "", line)


def test_etag_cache_and_counters_survive_concurrent_reads() -> None:
    sequential = etag_run(1)
    assert "github core 396 [GET issues/<value> 396], free 804 (304 600, cached 204)" in sequential[2]
    assert etag_run(6) == sequential


def test_sqlite_stores_serve_worker_threads(tmp_path: Path) -> None:
    database = tmp_path / "orch.db"
    with sqlite3.connect(database) as setup:
        setup.execute(
            f"CREATE TABLE {FEEDER_TABLE} (repo TEXT, issue TEXT, ticket_id TEXT, pr_number TEXT, base_branch TEXT)"
        )
        setup.executemany(
            f"INSERT INTO {FEEDER_TABLE} VALUES (?, ?, ?, ?, ?)",
            [(REPO, str(n), f"T{n}", str(100 + n), f"base-{n}") for n in range(6)],
        )
    risks, pulls, cache, globs = (
        IntakeRisks(database),
        FedPulls(database),
        GhCacheExpiries(database),
        RequiredGlobs(database),
    )

    def work(n: int) -> tuple[object, ...]:
        key = ("api", f"repos/{REPO}/pulls/{n}")
        cache.keep(key, WALL + 60, WALL)
        return (
            risks.keep(REPO, f"T{n}", "low"),
            risks.keep(REPO, f"T{n}", "high"),
            pulls.get(REPO, str(n)),
            pulls.base(REPO, str(n)),
            cache.replays(key, WALL),
            globs.observe(REPO, f"base-{n}", ["a"], 1.0),
            globs.observe(REPO, f"base-{n}", ["a", "b"], 2.0),
        )

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(work, range(6)))

    assert results == [
        ("low", "high", str(100 + n), f"base-{n}", True, (), (CIChange("required-set", 2.0, ("b",)),))
        for n in range(6)
    ]


def test_a_retry_waits_out_a_backoff_another_worker_set() -> None:
    timed_out, limited_seen = threading.Event(), threading.Event()
    sent: list[int] = []

    def gh(argv: list[str], timeout: float) -> GhResult:
        item = int(argv[-1].rsplit("/", 1)[1])
        sent.append(item)
        if item == 1 and not timed_out.is_set():
            timed_out.set()
            raise subprocess.TimeoutExpired(argv, timeout)
        if item == 1:
            return GhResult(0, "HTTP/2.0 200 OK\r\n\r\n{}", "")
        assert timed_out.wait(5), "item 1 never timed out"
        return limited(X_RateLimit_Reset=int(WALL + 900), Retry_After=30)

    def sleep(seconds: float) -> None:
        assert limited_seen.wait(5), "item 2 never saw its 403"

    poller = source(2, gh_runner=gh, clock=lambda: 1_000.0, sleep=sleep)

    def read(item: int) -> str:
        try:
            return poller._gh_call(f"repos/{REPO}/issues/{item}")
        finally:
            if item == 2:
                limited_seen.set()

    results = poller.fan_out([1, 2], read)

    assert sent == [1, 2]
    assert isinstance(results[0], QuotaDeferred)


def test_a_304_serves_the_body_its_validator_named() -> None:
    worker = threading.local()
    stale_sent, updated = threading.Event(), threading.Event()
    validators: list[str] = []
    key = f"repos/{REPO}/issues/1"

    def ok(tag: str) -> GhResult:
        return GhResult(0, f'HTTP/2.0 200 OK\r\netag: "{tag}"\r\n\r\n{tag}', "")

    def gh(argv: list[str], timeout: float) -> GhResult:
        validators.extend(part for part in argv if part.startswith("If-None-Match"))
        item = getattr(worker, "item", None)
        if item is None:
            return ok("one")
        if item == 1:
            assert stale_sent.wait(5), "item 0 never sent its request"
            return ok("two")
        stale_sent.set()
        assert updated.wait(5), "item 1 never stored its 200"
        return GhResult(0, "HTTP/2.0 304 Not Modified\r\n\r\n", "")

    poller = source(2, gh_runner=gh)
    assert poller._gh_call(key) == "one"
    validators.clear()

    def read(item: int) -> str:
        worker.item = item
        try:
            return poller._gh_call(key)
        finally:
            if item == 1:
                updated.set()

    assert poller.fan_out([0, 1], read) == ["one", "two"]
    assert validators == ['If-None-Match: "one"'] * 2
