from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from email.utils import formatdate
from unittest.mock import patch

import pytest

from lib.dispatch.cycle_clock import CycleClock
from lib.dispatcher import TicketRef
from lib.github_actions import GhResult
from lib.poll_source import (
    LivePollSource,
    PollCycleError,
    QuotaDeferred,
    RATE_PAUSE_REMAINING,
    RATE_RESET_GRACE_SECONDS,
    READ_DEADLINE_SECONDS,
    SECONDARY_BACKOFF_SECONDS,
    TRACKED_READ_BUDGET_SECONDS,
)
from tests.test_live_poll import FACTORY, FakeGh, config, open_pull, ready_comment

WALL = 1_800_000_000.0
REPOS = tuple(f"acme/repo{n}" for n in range(6))
FACTORY_FAILS = "acme/repo2"
LIST_FAILS = "acme/repo4"


def project_gh(repo: str) -> FakeGh:
    gh = FakeGh(FACTORY.format(tickets="github", ship="merge"))
    gh.fail_factory = repo == FACTORY_FAILS
    gh.comments = [ready_comment(9, gh.head)]
    number = int(repo[-1])
    gh.issues = [
        {"number": 10 + number, "pull_request": {}, "labels": [{"name": "orch:state/intake"}]},
        {"number": 20 + number, "pull_request": {}, "labels": [], "comments": 1, "updated_at": "2026-11-11T12:00:00Z"},
        {"number": 30 + number, "labels": []},
        {"number": "bad", "pull_request": {}, "labels": [{"name": "orch:state/intake"}]},
    ]
    return gh


class Server:
    def __init__(self, seed: int | None, slow: str | None = None) -> None:
        self.projects = {repo: project_gh(repo) for repo in REPOS}
        self.rng = random.Random(seed)
        self.slow = slow
        self.lock = threading.Lock()
        self.live = 0
        self.peak = 0
        self.remaining = 5000
        self.slow_seconds = 0.05
        self.rate_on_plain_reads = True
        self.held: str | None = None
        self.held_for_slow_charges = 0
        self.slow_charges = 0
        self.charged = threading.Condition(self.lock)

    def __call__(self, argv: list[str], timeout: float) -> GhResult:
        endpoint = next(part for part in argv if part.startswith("repos/"))
        repo = "/".join(endpoint.split("/")[1:3])
        with self.lock:
            delay = self.slow_seconds if repo == self.slow else self.rng.uniform(0, 0.01)
            self.live += 1
            self.peak = max(self.peak, self.live)
        time.sleep(delay)
        with self.lock:
            self.live -= 1
        if repo == LIST_FAILS and "/issues?state=open" in endpoint:
            result = GhResult(1, "", "gh: Server Error (HTTP 500)")
        else:
            result = self.projects[repo](argv, timeout)
        etag = hashlib.sha1(result.stdout.encode()).hexdigest()
        not_modified = result.returncode == 0 and f'If-None-Match: "{etag}"' in argv
        with self.charged:
            if not not_modified:
                self.remaining -= 1
            rate = {
                "x-ratelimit-limit": "5000",
                "x-ratelimit-remaining": str(self.remaining),
                "x-ratelimit-reset": str(int(WALL) + 600),
            }
            if repo == self.slow:
                self.slow_charges += 1
                self.charged.notify_all()
            if repo == self.held and "--include" not in argv:
                released_at = self.slow_charges + self.held_for_slow_charges
                self.charged.wait_for(lambda: self.slow_charges >= released_at, timeout=0.3)
        quota = "".join(f"{name}: {value}\n" for name, value in rate.items())
        if "--include" not in argv or result.returncode:
            return replace(result, rate_headers=rate) if self.rate_on_plain_reads else result
        if not_modified:
            return GhResult(1, f"HTTP/2.0 304 Not Modified\n{quota}\n", "gh: HTTP 304\n")
        return GhResult(0, f'HTTP/2.0 200 OK\nETag: "{etag}"\n{quota}\n{result.stdout}', "")


def multi_project_config(repos: tuple[str, ...]):
    base = config()
    (project,) = base.projects
    return replace(
        base,
        projects=tuple(
            replace(project, repo=repo, ready_starts_review=n % 2 == 1)
            for n, repo in enumerate(repos)
        ),
    )


def locked_terminal(*_: object) -> None:
    raise sqlite3.OperationalError("database is locked")


def candidate_cycles(
    workers: int,
    seed: int | None,
    server: Server | None = None,
    terminal_sink=None,
    repos: tuple[str, ...] = REPOS,
) -> tuple[object, ...]:
    errors: list[tuple[str, str, str]] = []
    deferrals: list[str] = []
    server = Server(seed) if server is None else server
    if terminal_sink is not None:
        server.projects["acme/repo0"].pull = {"merged": True}
    poller = LivePollSource(
        multi_project_config(repos),
        gh_runner=server,
        read_workers=workers,
        wall=lambda: WALL,
        sleep=lambda _: None,
        error_sink=lambda *call: errors.append(call),
        deferral_sink=deferrals.append,
        terminal_sink=terminal_sink,
    )
    poller._candidate_comments[("acme/repo1", "99")] = ("2026-01-01T00:00:00Z", 1, ())
    cycles = []
    for _ in range(2):
        clock = CycleClock(wall=lambda: WALL, monotonic=lambda: 0.0)
        poller.cycle_clock = clock
        clock.start()
        poller.begin_cycle()
        with clock.phase("github-candidates"):
            tickets = poller.github_candidates("orch:state/")
        cycle_errors = list(poller._cycle_errors)
        with suppress(PollCycleError):
            poller.end_cycle()
        cycles.append(
            (
                [(t.repo, t.ticket_id, t.admitted_by_ready, t.current_head) for t in tickets],
                cycle_errors,
                clock.end(),
            )
        )
    return (
        cycles,
        errors,
        deferrals,
        dict(poller._candidate_comments),
        dict(poller._etag_cache),
    )


@pytest.mark.parametrize("workers", [1, 6])
def test_projects_are_read_on_read_workers_threads(workers: int) -> None:
    server = Server(0)
    candidate_cycles(workers, None, server)
    assert (server.peak > 1) == (workers > 1)


def test_candidates_match_one_worker_under_random_latency() -> None:
    sequential = candidate_cycles(1, None)
    (first, _), *_ = sequential
    assert [repo for repo, *_ in first[0]] == [
        "acme/repo0", "acme/repo1", "acme/repo1", "acme/repo3", "acme/repo3", "acme/repo5", "acme/repo5"
    ]
    assert sorted(key for key in sequential[3]) == [
        ("acme/repo1", "21"), ("acme/repo3", "23"), ("acme/repo5", "25")
    ]
    assert sequential[4]
    for seed in range(5):
        assert candidate_cycles(6, seed) == sequential, seed


def mixed_reads_cycle(workers: int, held_for_slow_charges: int = 0) -> tuple[object, ...]:
    server = Server(0, slow="acme/slow")
    server.slow_seconds = 0.1
    server.rate_on_plain_reads = False
    server.held = "acme/fast"
    server.held_for_slow_charges = held_for_slow_charges
    server.projects = {
        repo: FakeGh(FACTORY.format(tickets="github", ship="merge")) for repo in ("acme/slow", "acme/fast")
    }
    server.projects["acme/fast"].issues = [open_pull(1, labels=("orch:state/intake",))]
    (first, _), errors, deferrals, *_ = candidate_cycles(
        workers, None, server, repos=("acme/slow", "acme/fast")
    )
    return first, errors, deferrals


@pytest.mark.parametrize("workers", [1, 6])
def test_the_cycle_line_reports_the_quota_left_after_mixed_reads(workers: int) -> None:
    first, errors, deferrals = mixed_reads_cycle(workers)
    tickets, cycle_errors, line = first

    assert [(repo, ticket) for repo, ticket, *_ in tickets] == [("acme/fast", "1")]
    assert (cycle_errors, errors, deferrals) == ([], [], [])
    assert line == mixed_reads_cycle(1)[0][2]
    assert line.endswith("; core 4991/5000 resets 10m")


@pytest.mark.parametrize("held_for_slow_charges", [1, 2, 9])
@pytest.mark.parametrize("workers", [1, 6])
def test_a_headerless_read_answered_after_newer_headers_is_charged_once(
    workers: int, held_for_slow_charges: int
) -> None:
    sequential_line = mixed_reads_cycle(1)[0][2]
    repos = ("acme/slow", "acme/fast")
    server = Server(0, slow="acme/slow")
    server.slow_seconds = 0.1
    server.rate_on_plain_reads = False
    server.held = "acme/fast"
    server.held_for_slow_charges = held_for_slow_charges
    server.projects = {
        repo: FakeGh(FACTORY.format(tickets="github", ship="merge")) for repo in repos
    }
    server.projects["acme/fast"].issues = [open_pull(1, labels=("orch:state/intake",))]

    now = [WALL]
    errors: list[tuple[str, str, str]] = []
    deferrals: list[str] = []
    cfg = multi_project_config(repos)
    poller = LivePollSource(
        cfg,
        gh_runner=server,
        read_workers=workers,
        wall=lambda: now[0],
        sleep=lambda _: None,
        error_sink=lambda *call: errors.append(call),
        deferral_sink=deferrals.append,
    )
    clock = CycleClock(wall=lambda: now[0], monotonic=lambda: 0.0)
    poller.cycle_clock = clock
    clock.start()
    poller.begin_cycle()
    with clock.phase("github-candidates"):
        tickets = poller.github_candidates("orch:state/")
    cycle_errors = list(poller._cycle_errors)
    with suppress(PollCycleError):
        poller.end_cycle()
    line = clock.end()

    assert [(t.repo, t.ticket_id) for t in tickets] == [("acme/fast", "1")]
    assert (cycle_errors, errors, deferrals) == ([], [], [])
    if workers == 1:
        assert line == sequential_line
        assert line.endswith("; core 4991/5000 resets 10m")
    else:
        prefix, core = line.rsplit("; core ", 1)
        expected_prefix, _ = sequential_line.rsplit("; core ", 1)
        assert prefix == expected_prefix
        match = re.fullmatch(r"(\d+)/5000 resets 10m", core)
        assert match is not None, line
        assert 4991 - 5 <= int(match.group(1)) <= 4991

    server.held = None
    now[0] += 61
    clock.start()
    poller.begin_cycle()
    with clock.phase("github-candidates"):
        poller.factory_context(cfg.projects[0])
    reconciled = clock.end()
    assert "(304 1, cached 0)" in reconciled, reconciled
    assert reconciled.endswith(f"; core {server.remaining}/5000 resets 9m"), reconciled


def test_a_failed_terminal_record_stays_with_its_ticket() -> None:
    sequential = candidate_cycles(1, None, terminal_sink=locked_terminal)
    (first, _), errors, *_ = sequential
    tickets, cycle_errors, _ = first

    assert {repo for repo, *_ in tickets} == {"acme/repo1", "acme/repo3", "acme/repo5"}
    assert ("acme/repo0", "10", "OperationalError: database is locked") in cycle_errors
    assert errors[: len(cycle_errors)] == cycle_errors
    for seed in range(3):
        assert candidate_cycles(6, seed, terminal_sink=locked_terminal) == sequential, seed


def test_a_failing_project_is_recorded_and_the_others_still_return() -> None:
    (first, _), errors, *_ = candidate_cycles(6, 0)
    tickets, cycle_errors, _ = first

    assert {repo for repo, *_ in tickets} == {"acme/repo0", "acme/repo1", "acme/repo3", "acme/repo5"}
    failed = [(repo, ticket) for repo, ticket, _ in cycle_errors if ticket == "-"]
    assert failed == [(FACTORY_FAILS, "-"), (LIST_FAILS, "-")]
    assert "HTTP 404" in dict(((r, t), why) for r, t, why in cycle_errors)[(FACTORY_FAILS, "-")]
    assert errors[: len(cycle_errors)] == cycle_errors


def _quota_race(
    *,
    seed_window: bool,
    report_not_modified: bool,
    headerless_charged_first: bool,
    headerless_sent_first: bool = False,
) -> tuple[str, int, str, int]:
    repos = ("acme/seed", "acme/report", "acme/plain")
    cfg = multi_project_config(repos)
    projects = {project.repo: project for project in cfg.projects}
    now = [WALL - 120.0 if report_not_modified else WALL]
    reset = int(WALL) + 600
    body = FACTORY.format(tickets="github", ship="merge")
    factory_json = json.dumps(
        {"encoding": "base64", "content": base64.b64encode(body.encode()).decode()}
    )
    factory_etag = f'"{hashlib.sha1(factory_json.encode()).hexdigest()}"'
    pull_json = json.dumps({"head": {"sha": "a" * 40}})

    lock = threading.Lock()
    remaining = 5000
    first_sent = threading.Event()
    second_sent = threading.Event()
    second_may_charge = threading.Event()
    report_observed = threading.Event()
    racing = False

    def rate_lines(left: int) -> str:
        return (
            f"x-ratelimit-limit: 5000\n"
            f"x-ratelimit-remaining: {left}\n"
            f"x-ratelimit-reset: {reset}\n"
        )

    def runner(argv: list[str], timeout: float) -> GhResult:
        nonlocal remaining
        endpoint = next(part for part in argv if part.startswith("repos/"))
        if endpoint == "repos/acme/seed/contents/factory.md":
            with lock:
                remaining -= 1
                left = remaining
            return GhResult(
                0,
                f"HTTP/2.0 200 OK\nETag: {factory_etag}\n{rate_lines(left)}\n{factory_json}",
                "",
            )
        if endpoint == "repos/acme/report/contents/factory.md":
            if not racing:
                not_modified = f"If-None-Match: {factory_etag}" in argv
                with lock:
                    if not not_modified:
                        remaining -= 1
                    left = remaining
                if not_modified:
                    return GhResult(
                        1,
                        f"HTTP/2.0 304 Not Modified\n{rate_lines(left)}\n",
                        "gh: HTTP 304\n",
                    )
                return GhResult(
                    0,
                    f"HTTP/2.0 200 OK\nETag: {factory_etag}\n{rate_lines(left)}\n{factory_json}",
                    "",
                )
            if headerless_sent_first:
                second_sent.set()
            else:
                first_sent.set()
                assert second_sent.wait(5), "headerless read was never sent"
            if headerless_charged_first:
                assert second_may_charge.wait(5), "headerless read never reached the server"
            not_modified = report_not_modified and f"If-None-Match: {factory_etag}" in argv
            with lock:
                if not not_modified:
                    remaining -= 1
                left = remaining
            if not headerless_charged_first:
                second_may_charge.set()
            if not_modified:
                return GhResult(
                    1,
                    f"HTTP/2.0 304 Not Modified\n{rate_lines(left)}\n",
                    "gh: HTTP 304\n",
                )
            return GhResult(
                0,
                f"HTTP/2.0 200 OK\nETag: {factory_etag}\n{rate_lines(left)}\n{factory_json}",
                "",
            )
        if endpoint == "repos/acme/plain/pulls/1":
            if headerless_sent_first:
                first_sent.set()
                assert second_sent.wait(5), "reporting read was never sent"
            else:
                second_sent.set()
            if not headerless_charged_first:
                assert second_may_charge.wait(5), "reporting read never reached the server"
            with lock:
                remaining -= 1
            if headerless_charged_first:
                second_may_charge.set()
            assert report_observed.wait(5), "reporting read never finished"
            return GhResult(0, pull_json, "")
        raise AssertionError(f"unexpected endpoint {endpoint}")

    poller = LivePollSource(
        cfg,
        gh_runner=runner,
        read_workers=2,
        wall=lambda: now[0],
        sleep=lambda _: None,
    )
    if report_not_modified:
        poller.begin_cycle()
        poller.factory_context(projects["acme/report"])
        now[0] = WALL
    elif seed_window:
        poller.begin_cycle()
        poller.factory_context(projects["acme/seed"])

    clock = CycleClock(wall=lambda: now[0], monotonic=lambda: 0.0)
    poller.cycle_clock = clock
    clock.start()
    poller.begin_cycle()
    racing = True

    errors: list[BaseException] = []

    def run_worker(fn) -> None:
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)
            first_sent.set()
            second_sent.set()
            second_may_charge.set()
            report_observed.set()

    report_thread = threading.Thread(
        target=run_worker, args=(lambda: poller.factory_context(projects["acme/report"]),)
    )
    plain_thread = threading.Thread(
        target=run_worker, args=(lambda: poller.github.pull_head("acme/plain", "1"),)
    )
    first_thread, second_thread = (
        (plain_thread, report_thread) if headerless_sent_first else (report_thread, plain_thread)
    )
    with clock.phase("github-candidates"):
        first_thread.start()
        assert first_sent.wait(5), "first concurrent read never started"
        second_thread.start()
        report_thread.join(5)
        assert not report_thread.is_alive(), "reporting read hung"
        report_observed.set()
        plain_thread.join(5)
        assert not plain_thread.is_alive(), "headerless read hung"
    assert not errors, errors
    overlap_line = clock.end()
    overlap_remaining = remaining

    racing = False
    now[0] += 61
    clock.start()
    poller.begin_cycle()
    with clock.phase("github-candidates"):
        poller.factory_context(projects["acme/report"])
    reconciled_line = clock.end()
    return overlap_line, overlap_remaining, reconciled_line, remaining


def test_a_headerless_read_sent_after_a_reporting_read_but_charged_first_is_conservative_and_reconciles() -> None:
    line, remaining, reconciled, reconciled_remaining = _quota_race(
        seed_window=True,
        report_not_modified=False,
        headerless_charged_first=True,
    )
    match = re.search(r"; core (\d+)/5000 resets 10m$", line)
    assert match is not None, line
    assert remaining - 1 <= int(match.group(1)) <= remaining
    assert reconciled.endswith(f"; core {reconciled_remaining}/5000 resets 9m"), reconciled


def test_unseeded_headerless_read_charged_first_is_conservative_and_reconciles_on_next_report() -> None:
    repos = ("acme/report", "acme/plain")
    cfg = multi_project_config(repos)
    projects = {project.repo: project for project in cfg.projects}
    now = [WALL]
    reset = int(WALL) + 600
    body = FACTORY.format(tickets="github", ship="merge")
    factory_json = json.dumps(
        {"encoding": "base64", "content": base64.b64encode(body.encode()).decode()}
    )
    factory_etag = f'"{hashlib.sha1(factory_json.encode()).hexdigest()}"'
    pull_json = json.dumps({"head": {"sha": "a" * 40}})

    lock = threading.Lock()
    remaining = 5000
    report_sent = threading.Event()
    plain_sent = threading.Event()
    plain_charged = threading.Event()
    report_observed = threading.Event()
    racing = True

    def rate_lines(left: int) -> str:
        return (
            f"x-ratelimit-limit: 5000\n"
            f"x-ratelimit-remaining: {left}\n"
            f"x-ratelimit-reset: {reset}\n"
        )

    def runner(argv: list[str], timeout: float) -> GhResult:
        nonlocal remaining
        endpoint = next(part for part in argv if part.startswith("repos/"))
        if endpoint == "repos/acme/report/contents/factory.md":
            if not racing:
                with lock:
                    left = remaining
                if f"If-None-Match: {factory_etag}" in argv:
                    return GhResult(
                        1,
                        f"HTTP/2.0 304 Not Modified\n{rate_lines(left)}\n",
                        "gh: HTTP 304\n",
                    )
                return GhResult(
                    0,
                    f"HTTP/2.0 200 OK\nETag: {factory_etag}\n{rate_lines(left)}\n{factory_json}",
                    "",
                )
            report_sent.set()
            assert plain_sent.wait(5), "headerless read was never sent"
            assert plain_charged.wait(5), "headerless read never reached the server"
            with lock:
                remaining -= 1
                left = remaining
            return GhResult(
                0,
                f"HTTP/2.0 200 OK\nETag: {factory_etag}\n{rate_lines(left)}\n{factory_json}",
                "",
            )
        if endpoint == "repos/acme/plain/pulls/1":
            plain_sent.set()
            with lock:
                remaining -= 1
            plain_charged.set()
            assert report_observed.wait(5), "reporting read never finished"
            return GhResult(0, pull_json, "")
        raise AssertionError(f"unexpected endpoint {endpoint}")

    poller = LivePollSource(
        cfg, gh_runner=runner, read_workers=2, wall=lambda: now[0], sleep=lambda _: None
    )
    clock = CycleClock(wall=lambda: now[0], monotonic=lambda: 0.0)
    poller.cycle_clock = clock
    clock.start()
    poller.begin_cycle()

    errors: list[BaseException] = []

    def run_worker(fn) -> None:
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)
            report_sent.set()
            plain_sent.set()
            plain_charged.set()
            report_observed.set()

    report_thread = threading.Thread(
        target=run_worker, args=(lambda: poller.factory_context(projects["acme/report"]),)
    )
    plain_thread = threading.Thread(
        target=run_worker, args=(lambda: poller.github.pull_head("acme/plain", "1"),)
    )
    with clock.phase("github-candidates"):
        report_thread.start()
        assert report_sent.wait(5), "reporting read never started"
        plain_thread.start()
        report_thread.join(5)
        assert not report_thread.is_alive(), "reporting read hung"
        report_observed.set()
        plain_thread.join(5)
        assert not plain_thread.is_alive(), "headerless read hung"
    assert not errors, errors

    line = clock.end()
    match = re.search(r"; core (\d+)/5000 resets 10m$", line)
    assert match is not None, line
    assert int(match.group(1)) <= remaining

    racing = False
    now[0] += 61
    clock.start()
    poller.begin_cycle()
    with clock.phase("github-candidates"):
        poller.factory_context(projects["acme/report"])
    reconciled = clock.end()
    assert reconciled.endswith(f"; core {remaining}/5000 resets 9m"), reconciled


def test_a_headerless_read_sent_after_a_304_read_but_charged_first_is_conservative_and_reconciles() -> None:
    line, remaining, reconciled, reconciled_remaining = _quota_race(
        seed_window=False,
        report_not_modified=True,
        headerless_charged_first=True,
    )
    match = re.search(r"; core (\d+)/5000 resets 10m$", line)
    assert match is not None, line
    assert remaining - 1 <= int(match.group(1)) <= remaining
    assert reconciled.endswith(f"; core {reconciled_remaining}/5000 resets 9m"), reconciled


@pytest.mark.parametrize("seed_window", [False, True])
@pytest.mark.parametrize("headerless_sent_first", [True, False])
def test_a_concurrent_headerless_read_charged_after_a_reporting_read_is_still_charged(
    seed_window: bool, headerless_sent_first: bool
) -> None:
    line, remaining, reconciled, reconciled_remaining = _quota_race(
        seed_window=seed_window,
        report_not_modified=False,
        headerless_charged_first=False,
        headerless_sent_first=headerless_sent_first,
    )
    assert line.endswith(f"; core {remaining}/5000 resets 10m"), line
    assert reconciled.endswith(f"; core {reconciled_remaining}/5000 resets 9m"), reconciled


def _floor_overlap_race(
    *,
    headerless_sent_first: bool = False,
    headerless_finishes_first: bool = False,
    prior_expired_window: bool = False,
    concurrent_write: bool = False,
) -> None:
    repos = ("acme/seed", "acme/report", "acme/plain")
    cfg = multi_project_config(repos)
    projects = {project.repo: project for project in cfg.projects}
    now = [WALL]
    reset = [int(WALL) + 600]
    body = FACTORY.format(tickets="github", ship="merge")
    factory_json = json.dumps(
        {"encoding": "base64", "content": base64.b64encode(body.encode()).decode()}
    )
    factory_etag = f'"{hashlib.sha1(factory_json.encode()).hexdigest()}"'
    pull_json = json.dumps({"head": {"sha": "a" * 40}})

    lock = threading.Lock()
    remaining = 100 if prior_expired_window else RATE_PAUSE_REMAINING + 2
    first_sent = threading.Event()
    second_sent = threading.Event()
    other_may_charge = threading.Event()
    report_observed = threading.Event()
    other_finished = threading.Event()

    def rate_lines(left: int) -> str:
        return (
            f"x-ratelimit-limit: 5000\n"
            f"x-ratelimit-remaining: {left}\n"
            f"x-ratelimit-reset: {reset[0]}\n"
        )

    def runner(argv: list[str], timeout: float) -> GhResult:
        nonlocal remaining
        endpoint = next(part for part in argv if part.startswith("repos/"))
        if endpoint == "repos/acme/seed/contents/factory.md":
            with lock:
                remaining -= 1
                left = remaining
            return GhResult(
                0,
                f"HTTP/2.0 200 OK\nETag: {factory_etag}\n{rate_lines(left)}\n{factory_json}",
                "",
            )
        if endpoint == "repos/acme/report/contents/factory.md":
            if headerless_sent_first:
                second_sent.set()
            else:
                first_sent.set()
                assert second_sent.wait(5), "overlapping call was never sent"
            with lock:
                remaining -= 1
                left = remaining
            other_may_charge.set()
            if headerless_finishes_first:
                assert other_finished.wait(5), "headerless read never finished"
            return GhResult(
                0,
                f"HTTP/2.0 200 OK\nETag: {factory_etag}\n{rate_lines(left)}\n{factory_json}",
                "",
            )
        if endpoint in ("repos/acme/plain/pulls/1", "repos/acme/plain/issues/1/comments"):
            if headerless_sent_first:
                first_sent.set()
                assert second_sent.wait(5), "reporting read was never sent"
            else:
                second_sent.set()
            assert other_may_charge.wait(5), "reporting read never reached the server"
            with lock:
                remaining -= 1
            if not headerless_finishes_first:
                assert report_observed.wait(5), "reporting read never finished"
            return GhResult(0, "{}" if concurrent_write else pull_json, "")
        if endpoint == "repos/acme/plain/pulls/2":
            with lock:
                remaining -= 1
            return GhResult(0, pull_json, "")
        raise AssertionError(f"unexpected endpoint {endpoint}")

    poller = LivePollSource(
        cfg, gh_runner=runner, read_workers=2, wall=lambda: now[0], sleep=lambda _: None
    )
    if prior_expired_window:
        poller.begin_cycle()
        poller.factory_context(projects["acme/seed"])
        now[0] = WALL + 700
        reset[0] = int(now[0]) + 600
        remaining = RATE_PAUSE_REMAINING + 2

    poller.begin_cycle()
    errors: list[BaseException] = []

    def run_worker(fn) -> None:
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)
            first_sent.set()
            second_sent.set()
            other_may_charge.set()
            report_observed.set()
            other_finished.set()

    report_thread = threading.Thread(
        target=run_worker, args=(lambda: poller.factory_context(projects["acme/report"]),)
    )
    other_action = (
        (lambda: poller.github.post_issue_comment("acme/plain", 1, "hello"))
        if concurrent_write
        else (lambda: poller.github.pull_head("acme/plain", "1"))
    )
    other_thread = threading.Thread(target=run_worker, args=(other_action,))
    first_thread, second_thread = (
        (other_thread, report_thread) if headerless_sent_first else (report_thread, other_thread)
    )
    first_thread.start()
    assert first_sent.wait(5), "first concurrent call never started"
    second_thread.start()
    if headerless_finishes_first:
        other_thread.join(5)
        assert not other_thread.is_alive(), "headerless read hung"
        other_finished.set()
        report_thread.join(5)
        assert not report_thread.is_alive(), "reporting read hung"
    else:
        report_thread.join(5)
        assert not report_thread.is_alive(), "reporting read hung"
        report_observed.set()
        other_thread.join(5)
        assert not other_thread.is_alive(), "overlapping call hung"
    assert not errors, errors
    assert remaining == RATE_PAUSE_REMAINING

    with pytest.raises(QuotaDeferred):
        poller.github.pull_head("acme/plain", "2")
    assert remaining == RATE_PAUSE_REMAINING


@pytest.mark.parametrize("headerless_sent_first", [False, True])
def test_unseeded_headerless_read_overlapping_first_anchor_defers_at_floor(
    headerless_sent_first: bool,
) -> None:
    _floor_overlap_race(headerless_sent_first=headerless_sent_first)


def test_unseeded_headerless_read_finishing_before_first_anchor_defers_at_floor() -> None:
    _floor_overlap_race(headerless_finishes_first=True)


def test_new_reset_window_headerless_read_overlapping_first_anchor_defers_at_floor() -> None:
    _floor_overlap_race(prior_expired_window=True)


def test_unseeded_concurrent_write_overlapping_first_anchor_defers_at_floor() -> None:
    _floor_overlap_race(concurrent_write=True)


def test_a_reporting_read_sent_before_the_first_window_does_not_mask_a_later_headerless_read() -> None:
    repos = ("acme/seed", "acme/report", "acme/plain")
    cfg = multi_project_config(repos)
    projects = {project.repo: project for project in cfg.projects}
    reset = int(WALL) + 600
    body = FACTORY.format(tickets="github", ship="merge")
    factory_json = json.dumps(
        {"encoding": "base64", "content": base64.b64encode(body.encode()).decode()}
    )
    factory_etag = f'"{hashlib.sha1(factory_json.encode()).hexdigest()}"'
    pull_json = json.dumps({"head": {"sha": "a" * 40}})

    lock = threading.Lock()
    remaining = 5000
    slow_sent = threading.Event()
    plain_sent = threading.Event()
    slow_observed = threading.Event()

    def ok_factory(left: int) -> GhResult:
        headers = (
            f"x-ratelimit-limit: 5000\n"
            f"x-ratelimit-remaining: {left}\n"
            f"x-ratelimit-reset: {reset}\n"
        )
        return GhResult(0, f"HTTP/2.0 200 OK\nETag: {factory_etag}\n{headers}\n{factory_json}", "")

    def runner(argv: list[str], timeout: float) -> GhResult:
        nonlocal remaining
        endpoint = next(part for part in argv if part.startswith("repos/"))
        if endpoint == "repos/acme/report/contents/factory.md":
            slow_sent.set()
            assert plain_sent.wait(5), "headerless read was never sent"
            with lock:
                remaining -= 1
                left = remaining
            return ok_factory(left)
        if endpoint == "repos/acme/seed/contents/factory.md":
            with lock:
                remaining -= 1
                left = remaining
            return ok_factory(left)
        if endpoint == "repos/acme/plain/pulls/1":
            plain_sent.set()
            assert slow_observed.wait(5), "slow reporting read never finished"
            with lock:
                remaining -= 1
            return GhResult(0, pull_json, "")
        raise AssertionError(f"unexpected endpoint {endpoint}")

    poller = LivePollSource(
        cfg, gh_runner=runner, read_workers=2, wall=lambda: WALL, sleep=lambda _: None
    )
    clock = CycleClock(wall=lambda: WALL, monotonic=lambda: 0.0)
    poller.cycle_clock = clock
    clock.start()
    poller.begin_cycle()

    errors: list[BaseException] = []

    def run_worker(fn) -> None:
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)
            slow_sent.set()
            plain_sent.set()
            slow_observed.set()

    slow_thread = threading.Thread(
        target=run_worker, args=(lambda: poller.factory_context(projects["acme/report"]),)
    )
    plain_thread = threading.Thread(
        target=run_worker, args=(lambda: poller.github.pull_head("acme/plain", "1"),)
    )
    with clock.phase("github-candidates"):
        slow_thread.start()
        assert slow_sent.wait(5), "slow reporting read never started"
        poller.factory_context(projects["acme/seed"])
        plain_thread.start()
        slow_thread.join(5)
        assert not slow_thread.is_alive(), "slow reporting read hung"
        slow_observed.set()
        plain_thread.join(5)
        assert not plain_thread.is_alive(), "headerless read hung"
    assert not errors, errors
    line = clock.end()
    assert line.endswith(f"; core {remaining}/5000 resets 10m"), line


class _StagedRead:
    def __init__(self, thread: threading.Thread, errors: list[BaseException]) -> None:
        self._thread = thread
        self._errors = errors

    def join(self) -> None:
        self._thread.join(timeout=5.0)
        assert not self._thread.is_alive()
        if self._errors:
            raise self._errors[0]


_FACTORY_BODY = json.dumps(FakeGh(FACTORY.format(tickets="github", ship="merge")).factory)
_FACTORY_ETAG = '"factory-etag"'


class _StagedQuotaHarness:
    def __init__(
        self,
        initial_remaining: int = 5000,
        *,
        now: float = WALL,
        clock: Callable[[], float] | None = None,
        tracked_read_budget_seconds: float | None = None,
        read_deadline_seconds: float | None = None,
        probe_handler: Callable[[list[str], float], GhResult] | None = None,
        warning_sink: Callable[[str], None] | None = None,
    ) -> None:
        self.lock = threading.Lock()
        self.remaining = initial_remaining
        self.now = now
        self.reset_epoch = int(WALL) + 600
        self.fail_probe = False
        self.probe_handler = probe_handler
        self._handlers: dict[tuple[bool, str], Callable[[], GhResult]] = {}
        self._pull_handlers: dict[str, Callable[[], GhResult]] = {}
        self._factory_handler: Callable[[list[str]], GhResult] | None = None
        self._events: list[threading.Event] = []
        self._reads: list[_StagedRead] = []
        self.poller = LivePollSource(
            config(),
            gh_runner=self._run,
            clock=time.monotonic if clock is None else clock,
            wall=self._wall,
            sleep=lambda _: None,
            read_deadline_seconds=(
                READ_DEADLINE_SECONDS if read_deadline_seconds is None else read_deadline_seconds
            ),
            tracked_read_budget_seconds=(
                TRACKED_READ_BUDGET_SECONDS
                if tracked_read_budget_seconds is None
                else tracked_read_budget_seconds
            ),
        )
        if warning_sink is not None:
            self.poller.warning_sink = warning_sink
        self.next_cycle()

    def __enter__(self) -> _StagedQuotaHarness:
        return self

    def __exit__(self, *_: object) -> None:
        for event in self._events:
            event.set()
        for read in self._reads:
            read._thread.join(timeout=5.0)

    def _wall(self) -> float:
        with self.lock:
            return self.now

    def set_wall(self, value: float) -> None:
        with self.lock:
            self.now = value

    def reset_window(self, remaining: int, reset_epoch: int) -> None:
        with self.lock:
            self.remaining = remaining
            self.reset_epoch = reset_epoch

    def next_cycle(self) -> CycleClock:
        self.clock = CycleClock(wall=self._wall, monotonic=lambda: 0.0)
        self.poller.cycle_clock = self.clock
        self.clock.start()
        self.poller.begin_cycle()
        return self.clock

    def event(self) -> threading.Event:
        ev = threading.Event()
        self._events.append(ev)
        return ev

    def wait(self, event: threading.Event) -> None:
        assert event.wait(timeout=5.0)

    def _run(self, argv: list[str], timeout: float) -> GhResult:
        if "rate_limit" in argv:
            with self.lock:
                handler = self.probe_handler
                fail = self.fail_probe
                remaining = self.remaining
                reset = self.reset_epoch
            if handler is not None:
                return handler(argv, timeout)
            if fail:
                return GhResult(1, "", "gh: HTTP 500")
            body = json.dumps(
                {"resources": {"core": {"limit": 5000, "remaining": remaining, "reset": reset}}}
            )
            return GhResult(0, body, "")
        endpoint = next(part for part in argv if part.startswith("repos/"))
        if "/contents/factory.md" in endpoint:
            assert self._factory_handler is not None
            return self._factory_handler(argv)
        if "/pulls/" in endpoint:
            number = endpoint.split("/pulls/")[1].split("/")[0]
            return self._pull_handlers[number]()
        number = endpoint.split("/issues/")[1].split("/")[0]
        is_write = "-X" in argv and "POST" in argv
        return self._handlers[(is_write, number)]()

    def factory_reply(
        self,
        status: int,
        argv: list[str],
        *,
        replayed: bool | None = None,
        remaining: int | None = None,
        date_wall: float | None = None,
    ) -> GhResult:
        if status == 304:
            assert f"If-None-Match: {_FACTORY_ETAG}" in argv
        with self.lock:
            if remaining is None:
                if status == 200 and not replayed:
                    self.remaining -= 1
                reported = self.remaining
            else:
                reported = remaining
            reset = self.reset_epoch
        lines = [
            f"HTTP/2.0 {status} {'Not Modified' if status == 304 else 'OK'}",
            *([] if status == 304 else [f"ETag: {_FACTORY_ETAG}"]),
            *([] if date_wall is None else [f"Date: {formatdate(date_wall, usegmt=True)}"]),
            "x-ratelimit-limit: 5000",
            f"x-ratelimit-remaining: {reported}",
            f"x-ratelimit-reset: {reset}",
        ]
        head = "\n".join(lines) + "\n\n"
        if status == 304:
            return GhResult(1, head, "gh: HTTP 304\n", replayed=replayed)
        return GhResult(0, head + _FACTORY_BODY, "", replayed=replayed)

    def charge(self, *, headered: bool, reset_epoch: int | None = None) -> GhResult:
        with self.lock:
            self.remaining -= 1
            remaining = self.remaining
            reset = self.reset_epoch if reset_epoch is None else reset_epoch
        if not headered:
            return GhResult(0, "[]", "")
        return GhResult(
            0,
            "[]",
            "",
            rate_headers={
                "x-ratelimit-limit": "5000",
                "x-ratelimit-remaining": str(remaining),
                "x-ratelimit-reset": str(reset),
            },
        )

    def _spawn(self, call: Callable[[], object]) -> _StagedRead:
        errors: list[BaseException] = []

        def target() -> None:
            try:
                call()
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=target, daemon=True)
        read = _StagedRead(thread, errors)
        self._reads.append(read)
        thread.start()
        return read

    def spawn(self, number: str, handler: Callable[[], GhResult]) -> _StagedRead:
        self._handlers[(False, number)] = handler
        return self._spawn(lambda: self.poller.github.list_comments("acme/widgets", number))

    def spawn_write(self, number: int | str, handler: Callable[[], GhResult]) -> _StagedRead:
        self._handlers[(True, str(number))] = handler
        return self._spawn(
            lambda: self.poller.github.post_issue_comment("acme/widgets", int(number), "body")
        )

    def spawn_factory(self, handler: Callable[[list[str]], GhResult]) -> _StagedRead:
        self._factory_handler = handler
        return self._spawn(lambda: self.poller.factory_context(self.poller.config.projects[0]))

    def baseline(self) -> None:
        self.spawn("100", lambda: self.charge(headered=True)).join()


def test_overlapping_headerless_read_debits_conservatively_and_heals_on_next_headered_read() -> None:
    with _StagedQuotaHarness() as h:
        h.baseline()
        s_admitted = h.event()
        f_charged = h.event()
        s_observed = h.event()

        def run_s() -> GhResult:
            s_admitted.set()
            h.wait(f_charged)
            return h.charge(headered=True)

        def run_f() -> GhResult:
            result = h.charge(headered=False)
            f_charged.set()
            h.wait(s_observed)
            return result

        s_read = h.spawn("1", run_s)
        h.wait(s_admitted)
        f_read = h.spawn("2", run_f)

        s_read.join()
        s_observed.set()
        f_read.join()

        assert h.remaining == 4997
        assert h.clock.end().endswith("; core 4996/5000 resets 10m")

        h.next_cycle()
        h.spawn("3", lambda: h.charge(headered=True)).join()

        assert h.remaining == 4996
        assert h.clock.end().endswith("; core 4996/5000 resets 10m")


def test_headerless_charged_after_headered_read_sent_first_is_still_charged() -> None:
    with _StagedQuotaHarness() as h:
        h.baseline()
        s_admitted = h.event()
        f_admitted = h.event()
        s_observed = h.event()

        def run_s() -> GhResult:
            s_admitted.set()
            h.wait(f_admitted)
            return h.charge(headered=True)

        def run_f() -> GhResult:
            f_admitted.set()
            h.wait(s_observed)
            return h.charge(headered=False)

        s_read = h.spawn("1", run_s)
        h.wait(s_admitted)
        f_read = h.spawn("2", run_f)

        s_read.join()
        s_observed.set()
        f_read.join()

        assert h.remaining == 4997
        assert h.clock.end().endswith("; core 4997/5000 resets 10m")


def test_headered_read_returning_after_later_headerless_read_keeps_both_charges() -> None:
    with _StagedQuotaHarness() as h:
        h.baseline()
        s_charged = h.event()
        f_observed = h.event()

        def run_s() -> GhResult:
            result = h.charge(headered=True)
            s_charged.set()
            h.wait(f_observed)
            return result

        s_read = h.spawn("1", run_s)
        h.wait(s_charged)
        h.spawn("2", lambda: h.charge(headered=False)).join()

        f_observed.set()
        s_read.join()

        assert h.remaining == 4997
        assert h.clock.end().endswith("; core 4997/5000 resets 10m")


@pytest.mark.parametrize("server_order", [("H1", "F", "H2"), ("H1", "H2", "F")])
@pytest.mark.parametrize("finish_order", [("H2", "H1", "F"), ("H2", "F", "H1")])
def test_stale_headered_read_is_ignored_and_overlapping_headerless_heals(
    server_order: tuple[str, str, str], finish_order: tuple[str, str, str]
) -> None:
    with _StagedQuotaHarness() as h:
        h.baseline()
        names = ("H1", "H2", "F")
        admitted = {name: h.event() for name in names}
        charge_go = {name: h.event() for name in names}
        charged = {name: h.event() for name in names}
        return_go = {name: h.event() for name in names}

        def make_handler(name: str) -> Callable[[], GhResult]:
            def run() -> GhResult:
                admitted[name].set()
                h.wait(charge_go[name])
                result = h.charge(headered=name != "F")
                charged[name].set()
                h.wait(return_go[name])
                return result

            return run

        reads: dict[str, _StagedRead] = {}
        for index, name in enumerate(names, start=1):
            reads[name] = h.spawn(str(index), make_handler(name))
            h.wait(admitted[name])

        for name in server_order:
            charge_go[name].set()
            h.wait(charged[name])

        for name in finish_order:
            return_go[name].set()
            reads[name].join()

        assert h.remaining == 4996
        if server_order == ("H1", "H2", "F"):
            assert h.clock.end().endswith("; core 4996/5000 resets 10m")
        else:
            assert h.clock.end().endswith("; core 4995/5000 resets 10m")
            h.next_cycle()
            h.spawn("4", lambda: h.charge(headered=True)).join()
            assert h.remaining == 4995
            assert h.clock.end().endswith("; core 4995/5000 resets 10m")


@pytest.mark.parametrize("with_in_flight", [False, True])
def test_external_spend_between_reports_does_not_exempt_a_later_headerless_read(
    with_in_flight: bool,
) -> None:
    with _StagedQuotaHarness() as h:
        h.baseline()
        x_admitted = h.event()
        x_release = h.event()
        x_read: _StagedRead | None = None
        if with_in_flight:
            def run_x() -> GhResult:
                x_admitted.set()
                h.wait(x_release)
                return GhResult(0, "[]", "")

            x_read = h.spawn("1", run_x)
            h.wait(x_admitted)

        with h.lock:
            h.remaining -= 5

        h.spawn("2", lambda: h.charge(headered=True)).join()
        h.spawn("3", lambda: h.charge(headered=False)).join()

        line = h.clock.end()
        if x_read is not None:
            x_release.set()
            x_read.join()

        assert h.remaining == 4992
        assert line.endswith("; core 4992/5000 resets 10m")


def test_cold_start_overlapping_headerless_read_reaches_floor_and_defers() -> None:
    with _StagedQuotaHarness(initial_remaining=52) as h:
        h_charged = h.event()
        f_admitted = h.event()
        h_done = h.event()

        def run_h() -> GhResult:
            result = h.charge(headered=True)
            h_charged.set()
            h.wait(f_admitted)
            return result

        def run_f() -> GhResult:
            f_admitted.set()
            h.wait(h_done)
            return h.charge(headered=False)

        h_read = h.spawn("1", run_h)
        h.wait(h_charged)
        f_read = h.spawn("2", run_f)

        h_read.join()
        h_done.set()
        f_read.join()

        assert h.remaining == 50
        assert h.clock.end().endswith("; core 50/5000 resets 10m")
        with pytest.raises(QuotaDeferred):
            h.spawn("3", lambda: h.charge(headered=False)).join()


def test_cold_start_headerless_finishing_before_headered_reaches_floor_and_defers() -> None:
    with _StagedQuotaHarness(initial_remaining=52) as h:
        h_charged = h.event()
        f_done = h.event()

        def run_h() -> GhResult:
            result = h.charge(headered=True)
            h_charged.set()
            h.wait(f_done)
            return result

        h_read = h.spawn("1", run_h)
        h.wait(h_charged)
        h.spawn("2", lambda: h.charge(headered=False)).join()

        f_done.set()
        h_read.join()

        assert h.remaining == 50
        assert h.clock.end().endswith("; core 50/5000 resets 10m")
        with pytest.raises(QuotaDeferred):
            h.spawn("3", lambda: h.charge(headered=False)).join()


def test_external_spend_with_overlapping_headerless_read_reaches_floor_and_defers() -> None:
    with _StagedQuotaHarness(initial_remaining=58) as h:
        h.baseline()
        h_admitted = h.event()
        f_admitted = h.event()
        h_charge_go = h.event()
        f_charge_go = h.event()

        def run_h() -> GhResult:
            h_admitted.set()
            h.wait(h_charge_go)
            return h.charge(headered=True)

        def run_f() -> GhResult:
            f_admitted.set()
            h.wait(f_charge_go)
            return h.charge(headered=False)

        h_read = h.spawn("1", run_h)
        h.wait(h_admitted)
        f_read = h.spawn("2", run_f)
        h.wait(f_admitted)

        with h.lock:
            h.remaining -= 5

        h_charge_go.set()
        h_read.join()
        f_charge_go.set()
        f_read.join()

        assert h.remaining == 50
        assert h.clock.end().endswith("; core 50/5000 resets 10m")
        with pytest.raises(QuotaDeferred):
            h.spawn("3", lambda: h.charge(headered=False)).join()


@pytest.mark.parametrize("with_baseline", [False, True])
def test_overlapping_write_reaches_floor_and_defers(with_baseline: bool) -> None:
    with _StagedQuotaHarness(initial_remaining=58 if with_baseline else 52) as h:
        if with_baseline:
            h.baseline()
            h_admitted = h.event()
            w_admitted = h.event()
            h_charge_go = h.event()
            w_charge_go = h.event()

            def run_h() -> GhResult:
                h_admitted.set()
                h.wait(h_charge_go)
                return h.charge(headered=True)

            def run_w() -> GhResult:
                w_admitted.set()
                h.wait(w_charge_go)
                return h.charge(headered=False)

            h_read = h.spawn("1", run_h)
            h.wait(h_admitted)
            w_call = h.spawn_write(2, run_w)
            h.wait(w_admitted)

            with h.lock:
                h.remaining -= 5

            h_charge_go.set()
            h_read.join()
            w_charge_go.set()
            w_call.join()
        else:
            h_charged = h.event()
            w_admitted = h.event()
            h_done = h.event()

            def run_h() -> GhResult:
                result = h.charge(headered=True)
                h_charged.set()
                h.wait(w_admitted)
                return result

            def run_w() -> GhResult:
                w_admitted.set()
                h.wait(h_done)
                return h.charge(headered=False)

            h_read = h.spawn("1", run_h)
            h.wait(h_charged)
            w_call = h.spawn_write(2, run_w)

            h_read.join()
            h_done.set()
            w_call.join()

        assert h.remaining == 50
        assert h.clock.end().endswith("; core 50/5000 resets 10m")
        with pytest.raises(QuotaDeferred):
            h.spawn("3", lambda: h.charge(headered=False)).join()


def test_headerless_read_from_expired_window_does_not_debit_new_window() -> None:
    with _StagedQuotaHarness(now=WALL + 599) as h:
        h.baseline()
        f_charged = h.event()
        h_done = h.event()

        def run_f() -> GhResult:
            result = h.charge(headered=False)
            f_charged.set()
            h.wait(h_done)
            return result

        f_read = h.spawn("1", run_f)
        h.wait(f_charged)

        h.set_wall(WALL + 601)
        h.reset_window(5000, int(WALL) + 4200)
        h.spawn("2", lambda: h.charge(headered=True, reset_epoch=int(WALL) + 4200)).join()

        h_done.set()
        f_read.join()

        assert h.remaining == 4999
        assert h.clock.end().endswith("; core 4999/5000 resets 60m")

        h.next_cycle()
        h.spawn("3", lambda: h.charge(headered=True, reset_epoch=int(WALL) + 4200)).join()

        assert h.remaining == 4998
        assert h.clock.end().endswith("; core 4998/5000 resets 60m")


def test_write_from_expired_window_does_not_debit_new_window() -> None:
    with _StagedQuotaHarness(now=WALL + 599) as h:
        h.baseline()
        w_charged = h.event()
        h_done = h.event()

        def run_w() -> GhResult:
            result = h.charge(headered=False)
            w_charged.set()
            h.wait(h_done)
            return result

        w_call = h.spawn_write(1, run_w)
        h.wait(w_charged)

        h.set_wall(WALL + 601)
        h.reset_window(5000, int(WALL) + 4200)
        h.spawn("2", lambda: h.charge(headered=True, reset_epoch=int(WALL) + 4200)).join()

        h_done.set()
        w_call.join()

        assert h.remaining == 4999
        assert h.clock.end().endswith("; core 4999/5000 resets 60m")

        h.next_cycle()
        h.spawn("3", lambda: h.charge(headered=True, reset_epoch=int(WALL) + 4200)).join()

        assert h.remaining == 4998
        assert h.clock.end().endswith("; core 4998/5000 resets 60m")


@pytest.mark.parametrize("is_write", [False, True])
def test_call_admitted_before_reset_and_billed_in_new_window_reaches_floor_and_defers(
    is_write: bool,
) -> None:
    with _StagedQuotaHarness(now=WALL + 599) as h:
        h.baseline()
        h_admitted = h.event()
        f_admitted = h.event()
        h_charge_go = h.event()
        f_charge_go = h.event()

        def run_h() -> GhResult:
            h_admitted.set()
            h.wait(h_charge_go)
            return h.charge(headered=True)

        def run_f() -> GhResult:
            f_admitted.set()
            h.wait(f_charge_go)
            return h.charge(headered=False)

        h_read = h.spawn("1", run_h)
        h.wait(h_admitted)
        f_call = h.spawn_write(2, run_f) if is_write else h.spawn("2", run_f)
        h.wait(f_admitted)

        h.set_wall(WALL + 601)
        h.reset_window(52, int(WALL) + 4200)

        h_charge_go.set()
        h_read.join()
        f_charge_go.set()
        f_call.join()

        assert h.remaining == 50
        assert h.clock.end().endswith("; core 50/5000 resets 60m")
        with pytest.raises(QuotaDeferred):
            h.spawn("3", lambda: h.charge(headered=False)).join()


def test_call_admitted_before_reset_and_billed_in_full_new_window_is_counted() -> None:
    with _StagedQuotaHarness(now=WALL + 599) as h:
        h.baseline()
        h_admitted = h.event()
        f_admitted = h.event()
        h_charge_go = h.event()
        f_charge_go = h.event()

        def run_h() -> GhResult:
            h_admitted.set()
            h.wait(h_charge_go)
            return h.charge(headered=True)

        def run_f() -> GhResult:
            f_admitted.set()
            h.wait(f_charge_go)
            return h.charge(headered=False)

        h_read = h.spawn("1", run_h)
        h.wait(h_admitted)
        f_read = h.spawn("2", run_f)
        h.wait(f_admitted)

        h.set_wall(WALL + 601)
        h.reset_window(5000, int(WALL) + 4200)

        h_charge_go.set()
        h_read.join()
        f_charge_go.set()
        f_read.join()

        assert h.remaining == 4998
        assert h.clock.end().endswith("; core 4998/5000 resets 60m")


@pytest.mark.parametrize("rollover_wall", [WALL + 601, WALL + 599])
def test_call_admitted_before_reset_finishing_before_headered_reaches_floor_and_defers(
    rollover_wall: float,
) -> None:
    with _StagedQuotaHarness(now=WALL + 599) as h:
        h.baseline()
        h_admitted = h.event()
        f_admitted = h.event()
        h_charge_go = h.event()
        h_charged = h.event()
        h_return_go = h.event()
        f_charge_go = h.event()

        def run_h() -> GhResult:
            h_admitted.set()
            h.wait(h_charge_go)
            result = h.charge(headered=True)
            h_charged.set()
            h.wait(h_return_go)
            return result

        def run_f() -> GhResult:
            f_admitted.set()
            h.wait(f_charge_go)
            return h.charge(headered=False)

        h_read = h.spawn("1", run_h)
        h.wait(h_admitted)
        f_read = h.spawn("2", run_f)
        h.wait(f_admitted)

        h.set_wall(rollover_wall)
        h.reset_window(52, int(WALL) + 4200)

        h_charge_go.set()
        h.wait(h_charged)
        f_charge_go.set()
        f_read.join()
        h_return_go.set()
        h_read.join()

        expected_minutes = 60 if rollover_wall > WALL + 600 else 61
        assert h.remaining == 50
        assert h.clock.end().endswith(f"; core 50/5000 resets {expected_minutes}m")
        with pytest.raises(QuotaDeferred):
            h.spawn("3", lambda: h.charge(headered=False)).join()


def test_call_admitted_before_reset_reaches_floor_even_when_probe_fails() -> None:
    with _StagedQuotaHarness(now=WALL + 599) as h:
        h.baseline()
        h_admitted = h.event()
        f_admitted = h.event()
        h_charge_go = h.event()
        f_charge_go = h.event()

        def run_h() -> GhResult:
            h_admitted.set()
            h.wait(h_charge_go)
            return h.charge(headered=True)

        def run_f() -> GhResult:
            f_admitted.set()
            h.wait(f_charge_go)
            return h.charge(headered=False)

        h_read = h.spawn("1", run_h)
        h.wait(h_admitted)
        f_read = h.spawn("2", run_f)
        h.wait(f_admitted)

        h.fail_probe = True
        h.set_wall(WALL + 601)
        h.reset_window(52, int(WALL) + 4200)

        h_charge_go.set()
        h_read.join()
        f_charge_go.set()
        f_read.join()

        assert h.remaining == 50
        assert h.clock.end().endswith("; core 50/5000 resets 60m")
        with pytest.raises(QuotaDeferred):
            h.spawn("3", lambda: h.charge(headered=False)).join()


@pytest.mark.parametrize("is_write", [False, True])
def test_expired_window_call_without_baseline_does_not_debit_new_window(
    is_write: bool,
) -> None:
    with _StagedQuotaHarness(now=WALL + 599) as h:
        f_charged = h.event()
        h_done = h.event()

        def run_f() -> GhResult:
            result = h.charge(headered=False)
            f_charged.set()
            h.wait(h_done)
            return result

        f_call = h.spawn_write(1, run_f) if is_write else h.spawn("1", run_f)
        h.wait(f_charged)

        h.set_wall(WALL + 601)
        h.reset_window(53, int(WALL) + 4200)
        h.spawn("2", lambda: h.charge(headered=True)).join()

        h_done.set()
        f_call.join()

        assert h.remaining == 52
        assert h.clock.end().endswith("; core 52/5000 resets 60m")

        h.next_cycle()
        h.spawn("3", lambda: h.charge(headered=False)).join()
        assert h.remaining == 51

        h.spawn("4", lambda: h.charge(headered=False)).join()
        assert h.remaining == 50
        assert h.clock.end().endswith("; core 50/5000 resets 60m")
        with pytest.raises(QuotaDeferred):
            h.spawn("5", lambda: h.charge(headered=False)).join()


def test_expired_window_call_without_baseline_finishing_before_headered_does_not_debit_new_window() -> None:
    with _StagedQuotaHarness(now=WALL + 599) as h:
        f_charged = h.event()
        f_release = h.event()
        h_charged = h.event()
        h_release = h.event()

        def run_f() -> GhResult:
            result = h.charge(headered=False)
            f_charged.set()
            h.wait(f_release)
            return result

        def run_h() -> GhResult:
            result = h.charge(headered=True)
            h_charged.set()
            h.wait(h_release)
            return result

        f_read = h.spawn("1", run_f)
        h.wait(f_charged)

        h.set_wall(WALL + 601)
        h.reset_window(5000, int(WALL) + 4200)
        h_read = h.spawn("2", run_h)
        h.wait(h_charged)

        f_release.set()
        f_read.join()
        h_release.set()
        h_read.join()

        assert h.remaining == 4999
        assert h.clock.end().endswith("; core 4999/5000 resets 60m")


def test_expired_window_probe_failure_heals_in_admit_before_deferring() -> None:
    with _StagedQuotaHarness(now=WALL + 599) as h:
        f_charged = h.event()
        h_done = h.event()

        def run_f() -> GhResult:
            result = h.charge(headered=False)
            f_charged.set()
            h.wait(h_done)
            return result

        f_read = h.spawn("1", run_f)
        h.wait(f_charged)

        h.fail_probe = True
        h.set_wall(WALL + 601)
        h.reset_window(52, int(WALL) + 4200)
        h.spawn("2", lambda: h.charge(headered=True)).join()

        h_done.set()
        f_read.join()

        assert h.remaining == 51
        assert h.clock.end().endswith("; core 50/5000 resets 60m")

        h.fail_probe = False
        h.next_cycle()
        h.spawn("3", lambda: h.charge(headered=False)).join()

        assert h.remaining == 50
        assert h.clock.end().endswith("; core 50/5000 resets 60m")
        with pytest.raises(QuotaDeferred):
            h.spawn("4", lambda: h.charge(headered=False)).join()


def test_fresh_equal_remaining_304_heals_overlap_debit_near_floor() -> None:
    with _StagedQuotaHarness(initial_remaining=55) as h:
        h.spawn_factory(lambda argv: h.factory_reply(200, argv)).join()
        assert h.remaining == 54

        f_charged = h.event()
        h_done = h.event()

        def run_f() -> GhResult:
            result = h.charge(headered=False)
            f_charged.set()
            h.wait(h_done)
            return result

        f_read = h.spawn("1", run_f)
        h.wait(f_charged)
        h.spawn("2", lambda: h.charge(headered=True)).join()
        h_done.set()
        f_read.join()

        assert h.remaining == 52
        assert h.clock.end().endswith("; core 51/5000 resets 10m")

        h.set_wall(WALL + 61)
        h.next_cycle()
        h.spawn_factory(lambda argv: h.factory_reply(304, argv, replayed=False)).join()

        assert h.remaining == 52
        assert h.clock.end().endswith("; core 52/5000 resets 9m")

        h.next_cycle()
        h.spawn("3", lambda: h.charge(headered=False)).join()
        assert h.remaining == 51

        h.spawn("4", lambda: h.charge(headered=False)).join()
        assert h.remaining == 50
        with pytest.raises(QuotaDeferred):
            h.spawn("5", lambda: h.charge(headered=False)).join()


def test_fresh_equal_remaining_304_heals_overlap_debit_at_shed_threshold() -> None:
    with _StagedQuotaHarness(initial_remaining=1003) as h:
        h.spawn_factory(lambda argv: h.factory_reply(200, argv)).join()
        assert h.remaining == 1002

        f_charged = h.event()
        h_done = h.event()

        def run_f() -> GhResult:
            result = h.charge(headered=False)
            f_charged.set()
            h.wait(h_done)
            return result

        f_read = h.spawn("1", run_f)
        h.wait(f_charged)
        h.spawn("2", lambda: h.charge(headered=True)).join()
        h_done.set()
        f_read.join()

        assert h.remaining == 1000
        assert h.clock.end().endswith("; core 999/5000 resets 10m")

        h.set_wall(WALL + 61)
        h.next_cycle()
        h.spawn_factory(lambda argv: h.factory_reply(304, argv, replayed=False)).join()

        assert h.remaining == 1000
        assert h.clock.end().endswith("; core 1000/5000 resets 9m")

        h.next_cycle()
        with h.clock.phase("github-candidates"):
            h.spawn("3", lambda: h.charge(headered=False)).join()
        assert h.remaining == 999


@pytest.mark.parametrize("replay_mode", ["flag", "ttl_cache", "stale_date"])
def test_replayed_equal_remaining_report_does_not_erase_legitimate_spend(
    replay_mode: str,
) -> None:
    with _StagedQuotaHarness(initial_remaining=53) as h:
        h.spawn_factory(lambda argv: h.factory_reply(200, argv)).join()
        assert h.remaining == 52

        h.spawn("1", lambda: h.charge(headered=False)).join()
        assert h.remaining == 51

        replayed_called = False
        if replay_mode in ("flag", "stale_date"):
            h.set_wall(WALL + 61)

        def run_replay(argv: list[str]) -> GhResult:
            nonlocal replayed_called
            replayed_called = True
            if replay_mode == "flag":
                return h.factory_reply(304, argv, replayed=True, remaining=52)
            if replay_mode == "ttl_cache":
                return h.factory_reply(304, argv, replayed=None, remaining=52)
            return h.factory_reply(304, argv, replayed=None, remaining=52, date_wall=WALL)

        h.spawn_factory(run_replay).join()
        assert replayed_called

        h.spawn("2", lambda: h.charge(headered=False)).join()
        expected_minutes = 10 if replay_mode == "ttl_cache" else 9
        assert h.remaining == 50
        assert h.clock.end().endswith(f"; core 50/5000 resets {expected_minutes}m")
        with pytest.raises(QuotaDeferred):
            h.spawn("3", lambda: h.charge(headered=False)).join()


@pytest.mark.parametrize(("status", "initial_remaining"), [(304, 53), (200, 54)])
def test_dated_ttl_replay_within_slack_defers_at_quota_floor(
    status: int, initial_remaining: int,
) -> None:
    with _StagedQuotaHarness(initial_remaining=initial_remaining) as h:
        h.spawn_factory(lambda argv: h.factory_reply(200, argv, date_wall=WALL)).join()
        h.set_wall(WALL + 61)
        h.next_cycle()
        cached: GhResult

        def fetch_factory(argv: list[str]) -> GhResult:
            nonlocal cached
            cached = h.factory_reply(status, argv, date_wall=WALL + 61)
            return cached

        h.spawn_factory(fetch_factory).join()
        assert h.remaining == 52
        h.spawn("1", lambda: h.charge(headered=False)).join()

        h.set_wall(WALL + 62)
        with patch.object(h.poller, "gh_runner", return_value=cached) as replay:
            (read,) = h.poller.factory_reads()
            replay.assert_called_once()
        assert read.reason is None
        assert h.remaining == 51
        assert h.clock.end().endswith("; core 51/5000 resets 9m")

        h.spawn("2", lambda: h.charge(headered=False)).join()
        assert h.remaining == 50
        assert h.clock.end().endswith("; core 50/5000 resets 9m")
        with pytest.raises(QuotaDeferred):
            h.spawn("3", lambda: h.charge(headered=False)).join()
        assert h.remaining == 50


def test_stale_in_flight_304_does_not_erase_legitimate_spend() -> None:
    with _StagedQuotaHarness(initial_remaining=53) as h:
        h.spawn_factory(lambda argv: h.factory_reply(200, argv)).join()
        assert h.remaining == 52

        h.set_wall(WALL + 61)
        read_304 = h.event()
        release_304 = h.event()

        def run_stale_304(argv: list[str]) -> GhResult:
            result = h.factory_reply(304, argv, replayed=False)
            read_304.set()
            h.wait(release_304)
            return result

        stale_304 = h.spawn_factory(run_stale_304)
        h.wait(read_304)

        h.spawn("1", lambda: h.charge(headered=False)).join()
        h.spawn("2", lambda: h.charge(headered=False)).join()

        release_304.set()
        stale_304.join()

        assert h.remaining == 50
        assert h.clock.end().endswith("; core 50/5000 resets 9m")
        with pytest.raises(QuotaDeferred):
            h.spawn("3", lambda: h.charge(headered=False)).join()


@pytest.mark.parametrize(
    ("tracked_budget", "read_deadline", "expected_max_timeout"),
    [
        (2.0, 1.0, 1.0),
        (0.5, 1.0, 0.5),
    ],
)
def test_admit_reconciliation_probe_respects_read_deadline_and_tracked_budget(
    tracked_budget: float,
    read_deadline: float,
    expected_max_timeout: float,
) -> None:
    mono = [1000.0]
    with _StagedQuotaHarness(
        now=WALL + 599,
        clock=lambda: mono[0],
        tracked_read_budget_seconds=tracked_budget,
        read_deadline_seconds=read_deadline,
    ) as h:
        f_charged = h.event()
        h_done = h.event()

        def run_f() -> GhResult:
            result = h.charge(headered=False)
            f_charged.set()
            h.wait(h_done)
            return result

        f_read = h.spawn("1", run_f)
        h.wait(f_charged)

        h.fail_probe = True
        h.set_wall(WALL + 601)
        h.reset_window(52, int(WALL) + 4200)
        h.spawn("2", lambda: h.charge(headered=True)).join()

        h_done.set()
        f_read.join()

        assert h.remaining == 51
        assert h.clock.end().endswith("; core 50/5000 resets 60m")

        probe_timeouts: list[float] = []

        def on_probe(argv: list[str], timeout: float) -> GhResult:
            probe_timeouts.append(timeout)
            mono[0] += timeout
            raise subprocess.TimeoutExpired(argv, timeout)

        h.fail_probe = False
        h.probe_handler = on_probe
        h.next_cycle()

        start = mono[0]
        tickets = h.poller.tracked_tickets((TicketRef("acme/widgets", "7", "github"),))

        assert tickets == ()
        assert probe_timeouts, "expected reconciliation probe in _admit"
        assert all(0 < timeout <= expected_max_timeout + 1e-6 for timeout in probe_timeouts), (
            f"probe timeouts {probe_timeouts} exceeded bound {expected_max_timeout}"
        )
        assert mono[0] - start <= expected_max_timeout + 1e-6, (
            f"elapsed {mono[0] - start} exceeded bound {expected_max_timeout}"
        )


def _run_completion_reconciliation_with_tracked_budget(
    read_elapsed: float,
) -> tuple[list[float], float]:
    mono = [1000.0]
    probe_timeouts: list[float] = []

    def on_probe(argv: list[str], timeout: float) -> GhResult:
        probe_timeouts.append(timeout)
        mono[0] += timeout
        raise subprocess.TimeoutExpired(argv, timeout)

    with _StagedQuotaHarness(
        now=WALL + 599,
        clock=lambda: mono[0],
        tracked_read_budget_seconds=1.0,
        read_deadline_seconds=5.0,
        probe_handler=on_probe,
    ) as h:
        h.baseline()
        h._factory_handler = lambda argv: h.factory_reply(200, argv)
        pull_charged = h.event()
        h_done = h.event()

        def run_pull() -> GhResult:
            with h.lock:
                h.remaining -= 1
            pull_charged.set()
            h.wait(h_done)
            mono[0] += read_elapsed
            return GhResult(0, json.dumps({"head": {"sha": "a" * 40}}), "")

        h._pull_handlers["7"] = run_pull
        start = mono[0]
        tracked = h._spawn(
            lambda: h.poller.tracked_tickets((TicketRef("acme/widgets", "7", "github"),))
        )
        h.wait(pull_charged)

        h.set_wall(WALL + 601)
        h.reset_window(55, int(WALL) + 4200)
        h.spawn("2", lambda: h.charge(headered=True)).join()

        h_done.set()
        tracked.join()
        return probe_timeouts, mono[0] - start


def test_completion_reconciliation_probe_respects_remaining_tracked_budget() -> None:
    probe_timeouts, elapsed = _run_completion_reconciliation_with_tracked_budget(0.9)

    assert probe_timeouts, "expected completion reconciliation probe within remaining budget"
    assert all(0 < timeout <= 0.1 + 1e-6 for timeout in probe_timeouts), (
        f"probe timeouts {probe_timeouts} exceeded remaining budget 0.1"
    )
    assert elapsed <= 1.0 + 1e-6, f"elapsed {elapsed} exceeded tracked budget 1.0"


def test_completion_reconciliation_probe_skips_when_tracked_budget_exhausted() -> None:
    probe_timeouts, elapsed = _run_completion_reconciliation_with_tracked_budget(1.0)

    assert probe_timeouts == [], f"expected no probe when budget exhausted, got {probe_timeouts}"
    assert elapsed == pytest.approx(1.0), f"elapsed {elapsed} exceeded tracked budget 1.0"


def test_reconciliation_probe_rate_limit_triggers_account_backoff() -> None:
    mono = [1000.0]
    warnings: list[str] = []
    rate_limit_429 = GhResult(
        1, "", "gh: You have exceeded a secondary rate limit (HTTP 429)"
    )

    with _StagedQuotaHarness(
        now=WALL + 599,
        clock=lambda: mono[0],
        probe_handler=lambda argv, timeout: rate_limit_429,
        warning_sink=warnings.append,
    ) as h:
        h.baseline()
        f_charged = h.event()
        h_done = h.event()

        def run_f() -> GhResult:
            result = h.charge(headered=False)
            f_charged.set()
            h.wait(h_done)
            return result

        f_read = h.spawn("1", run_f)
        h.wait(f_charged)

        h.set_wall(WALL + 601)
        h.reset_window(55, int(WALL) + 4200)
        h.spawn("2", lambda: h.charge(headered=True)).join()

        h_done.set()
        f_read.join()

        assert h.poller._backoffs.get(None) == 1000.0 + SECONDARY_BACKOFF_SECONDS
        assert any("github throttle:" in line and "rate limit" in line for line in warnings), (
            warnings
        )

        dispatched = 0

        def run_next() -> GhResult:
            nonlocal dispatched
            dispatched += 1
            return h.charge(headered=False)

        with pytest.raises(QuotaDeferred):
            h.spawn("3", run_next).join()
        assert dispatched == 0

        mono[0] = 1059.0
        with pytest.raises(QuotaDeferred):
            h.spawn("3", run_next).join()
        assert dispatched == 0

        mono[0] = 1060.0
        h.spawn("3", run_next).join()
        assert dispatched == 1


@pytest.mark.parametrize(
    ("reset_remaining", "phase", "expected_wait"),
    [
        (1001, "github-candidates", SECONDARY_BACKOFF_SECONDS),
        (52, None, (int(WALL) + 4200) - (WALL + 601) + RATE_RESET_GRACE_SECONDS),
    ],
    ids=["shed", "floor"],
)
def test_admit_reconciliation_probe_rate_limit_triggers_account_backoff(
    reset_remaining: int,
    phase: str | None,
    expected_wait: float,
) -> None:
    mono = [1000.0]
    warnings: list[str] = []
    rate_limit_429 = GhResult(
        1, "", "gh: You have exceeded a secondary rate limit (HTTP 429)"
    )

    with _StagedQuotaHarness(
        now=WALL + 599,
        clock=lambda: mono[0],
        warning_sink=warnings.append,
    ) as h:
        f_charged = h.event()
        h_done = h.event()

        def run_f() -> GhResult:
            result = h.charge(headered=False)
            f_charged.set()
            h.wait(h_done)
            return result

        f_read = h.spawn("1", run_f)
        h.wait(f_charged)

        h.fail_probe = True
        h.set_wall(WALL + 601)
        h.reset_window(reset_remaining, int(WALL) + 4200)
        h.spawn("2", lambda: h.charge(headered=True)).join()

        h_done.set()
        f_read.join()

        probe_calls = 0

        def on_probe(argv: list[str], timeout: float) -> GhResult:
            nonlocal probe_calls
            probe_calls += 1
            return rate_limit_429

        h.fail_probe = False
        h.probe_handler = on_probe

        dispatched = 0

        def run_next() -> GhResult:
            nonlocal dispatched
            dispatched += 1
            return h.charge(headered=False)

        with h.clock.phase(phase) if phase is not None else suppress():
            with pytest.raises(QuotaDeferred):
                h.spawn("3", run_next).join()

        assert probe_calls == 1
        assert dispatched == 0
        assert h.poller._backoffs.get(None) == 1000.0 + expected_wait
        assert any("github throttle:" in line and "rate limit" in line for line in warnings), (
            warnings
        )

        with h.clock.phase(phase) if phase is not None else suppress():
            with pytest.raises(QuotaDeferred):
                h.spawn("4", run_next).join()

        assert probe_calls == 1, "backoff must prevent a repeat reconciliation probe"
        assert dispatched == 0


def test_write_reconciliation_probe_rate_limit_triggers_account_backoff() -> None:
    mono = [1000.0]
    warnings: list[str] = []
    rate_limit_429 = GhResult(
        1, "", "gh: You have exceeded a secondary rate limit (HTTP 429)"
    )

    with _StagedQuotaHarness(
        now=WALL + 599,
        clock=lambda: mono[0],
        probe_handler=lambda argv, timeout: rate_limit_429,
        warning_sink=warnings.append,
    ) as h:
        h.baseline()
        w_charged = h.event()
        h_done = h.event()

        def run_w() -> GhResult:
            result = h.charge(headered=False)
            w_charged.set()
            h.wait(h_done)
            return result

        w_call = h.spawn_write(1, run_w)
        h.wait(w_charged)

        h.set_wall(WALL + 601)
        h.reset_window(55, int(WALL) + 4200)
        h.spawn("2", lambda: h.charge(headered=True)).join()

        h_done.set()
        w_call.join()

        assert h.poller._backoffs.get(None) == 1000.0 + SECONDARY_BACKOFF_SECONDS
        assert any("github throttle:" in line and "rate limit" in line for line in warnings), (
            warnings
        )

        dispatched = 0

        def run_next() -> GhResult:
            nonlocal dispatched
            dispatched += 1
            return h.charge(headered=False)

        with pytest.raises(QuotaDeferred):
            h.spawn("3", run_next).join()
        assert dispatched == 0
