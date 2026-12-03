from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import sqlite3
import threading
import time
from contextlib import suppress
from dataclasses import replace

import pytest

from lib.dispatch.cycle_clock import CycleClock
from lib.github_actions import GhResult
from lib.poll_source import LivePollSource, PollCycleError, QuotaDeferred, RATE_PAUSE_REMAINING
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
