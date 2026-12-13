import json
import random
import re
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from lib.dispatch.cycle_clock import CycleClock
from lib.dispatcher import TicketRef, TrackedTicket
from lib.github_actions import GhResult
from lib.orch_yml import LinearConfig, OrchConfig, Project
from lib.poll_source import GhCacheExpiries, HTTPResult, LivePollSource, PollCycleError
from tests.test_live_poll import FACTORY, FakeGh, linear_issue
from tests.test_poll_tracked_read_cost import (
    ALIAS,
    REPO,
    GitHub,
    Pull,
    add_comment,
    fail_check,
    push,
    relabel,
)

GADGETS = "acme/zzgadgets"
LINEAR = "acme/linear"
WALL = 1_800_000_000.0
NOT_MODIFIED = GhResult(1, "HTTP/2.0 304 Not Modified\r\n\r\n", "gh: HTTP 304\n")
ETAG = re.compile(r'etag: ("[^"]+")')
Runner = Callable[[list[str], float], GhResult]


class Repo(GitHub):
    def __init__(self, name: str, *pulls: Pull):
        super().__init__(*pulls)
        self.name = name
        self.failing: set[str] = set()
        self.not_modified = 0

    def __call__(self, argv, timeout) -> GhResult:
        short = self.name.split("/")[1]
        call = [
            part.replace(f"repos/{self.name}/", f"repos/{REPO}/").replace(
                f"name={short}", "name=widgets"
            )
            for part in argv
        ]
        if any(part == f"repos/{REPO}/pulls/{number}" for number in self.failing for part in call):
            return GhResult(1, "", "boom")
        result = super().__call__(call, timeout)
        etag = ETAG.search(result.stdout)
        if etag and f"If-None-Match: {etag.group(1)}" in call:
            with self.calls_lock:
                self.not_modified += 1
            return NOT_MODIFIED
        return result


def repo_of(argv: list[str]) -> str:
    for part in argv:
        if part.startswith("repos/"):
            return "/".join(part.split("/")[1:3])
    fields = dict(part.partition("=")[::2] for part in argv if part.startswith(("owner=", "name=")))
    return f"{fields['owner']}/{fields['name']}"


class Hub:
    def __init__(self, routes: dict[str, Runner], seed: int | None = None):
        self.routes = routes
        self.seed = seed
        self.lock = threading.Lock()
        self.in_flight = 0
        self.most_in_flight = 0

    def __call__(self, argv, timeout) -> GhResult:
        with self.lock:
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            if self.seed is not None:
                time.sleep(random.Random(f"{self.seed} {argv}").uniform(0, 0.02))
            return self.routes[repo_of(list(argv))](list(argv), timeout)
        finally:
            with self.lock:
                self.in_flight -= 1


def linear_transport(url, headers, body, timeout) -> HTTPResult:
    identifier = json.loads(body)["variables"]["id"]
    issue = None if identifier == "AUT-9" else linear_issue(identifier=identifier)
    return HTTPResult(200, json.dumps({"data": {"issue": issue}}))


def orch_config() -> OrchConfig:
    return OrchConfig(
        poll_seconds=60,
        projects=(
            Project(REPO, factory_ref="main"),
            Project(GADGETS, factory_ref="main"),
            Project(LINEAR, factory_ref="main", linear_project_ids=frozenset({"project-1"})),
        ),
        linear=LinearConfig("LINEAR_KEY"),
        trusted_logins={"grok-login": frozenset({"grok-bot"})},
        trusted_linear_users={"linear:user-1": frozenset({"grok-bot"})},
    )


def pull(number: int, **fields) -> Pull:
    return Pull(number, head=f"{number:040x}", **fields)


@dataclass
class World:
    read_workers: int
    seed: int | None = None
    real_clock: bool = False
    budget: float = 120.0
    now: float = 0.0
    errors: list[tuple[str, str, str]] = field(default_factory=list)
    deferrals: list[str] = field(default_factory=list)
    terminal: list[tuple[str, str, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.widgets = Repo(
            REPO,
            pull(12),
            pull(13),
            pull(14, state="closed"),
            pull(15, state="closed", merged=True),
            pull(16),
            pull(17),
        )
        self.widgets.failing = {"16"}
        self.gadgets = Repo(GADGETS, pull(30), pull(31), pull(32))
        self.gadgets.failing = {"32"}
        self.routes: dict[str, Runner] = {
            REPO: self.widgets,
            GADGETS: self.gadgets,
            LINEAR: FakeGh(FACTORY.format(tickets="linear", ship="handoff")),
        }
        self.hub = Hub(self.routes, self.seed)
        self.source = LivePollSource(
            orch_config(),
            environ={"LINEAR_KEY": "key"},
            gh_runner=self.hub,
            linear_transport=linear_transport,
            error_sink=lambda *error: self.errors.append(error),
            deferral_sink=self.deferrals.append,
            terminal_sink=lambda repo, number, reason, ticket: self.terminal.append(
                (repo, number, reason)
            ),
            clock=time.monotonic if self.real_clock else lambda: self.now,
            wall=lambda: WALL + self.now,
            sleep=lambda seconds: None,
            tracked_read_budget_seconds=self.budget,
            read_workers=self.read_workers,
        )

    def cycle(self, refs: tuple[TicketRef, ...]) -> dict:
        self.now += 60
        clock = CycleClock(wall=lambda: WALL + self.now, monotonic=lambda: self.now)
        self.source.cycle_clock = clock
        clock.start()
        self.source.begin_cycle()
        with clock.phase("tracked-read"):
            tickets = self.source.tracked_tickets(refs)
        try:
            self.source.end_cycle()
            failure = None
        except PollCycleError as exc:
            failure = str(exc)
        source = self.source
        return {
            "tickets": tickets,
            "cycle errors": list(source._cycle_errors),
            "failure": failure,
            "end line": clock.end(),
            "closed reads": set(source._closed_reads),
            "tracked turns": dict(source._tracked_turns),
            "etag cache": dict(source._etag_cache),
            "linear requests": source._linear_requests,
            "linear complexity": source._linear_complexity,
            "linear cursor": source._linear_tracked_cursor,
        }


PARITY_REFS = (
    TicketRef(REPO, "12", "github"),
    TicketRef(GADGETS, "30", "github"),
    TicketRef(LINEAR, "AUT-2", "linear"),
    TicketRef(REPO, "13", "github"),
    TicketRef(REPO, "14", "github", closed=True),
    TicketRef(LINEAR, "AUT-3", "linear", closed=True),
    TicketRef(GADGETS, "31", "github"),
    TicketRef(REPO, "15", "github"),
    TicketRef(LINEAR, "AUT-9", "linear"),
    TicketRef(REPO, "16", "github"),
    TicketRef(GADGETS, "32", "github"),
    TicketRef(LINEAR, "AUT-1", "linear"),
    TicketRef(REPO, "17", "github"),
)


def parity_run(read_workers: int) -> tuple[World, list[dict]]:
    world = World(read_workers, seed=2640)
    changes = [
        [],
        [lambda: add_comment(world.widgets.pulls["12"]), lambda: push(world.gadgets.pulls["31"])],
        [lambda: fail_check(world.widgets.pulls["17"]), lambda: relabel(world.gadgets.pulls["30"])],
    ]
    cycles = []
    for change in changes:
        for apply in change:
            apply()
        cycles.append(world.cycle(PARITY_REFS))
    return world, cycles


def test_six_workers_read_tracked_tickets_exactly_as_one_worker_does() -> None:
    serial, serial_cycles = parity_run(1)
    parallel, parallel_cycles = parity_run(6)

    assert serial.hub.most_in_flight == 1
    assert parallel.hub.most_in_flight > 1
    for number, (one, six) in enumerate(zip(serial_cycles, parallel_cycles, strict=True)):
        for key in one:
            assert six[key] == one[key], f"cycle {number + 1} {key}"
    assert parallel.errors == serial.errors
    assert parallel.deferrals == serial.deferrals
    assert parallel.terminal == serial.terminal
    assert (parallel.widgets.not_modified, parallel.gadgets.not_modified) == (
        serial.widgets.not_modified,
        serial.gadgets.not_modified,
    )

    assert serial.widgets.not_modified > 0
    assert serial.terminal == [(REPO, "15", "merged")] * 3
    assert [(repo, ticket) for repo, ticket, _ in serial.errors] == [
        (LINEAR, "AUT-9"),
        (REPO, "16"),
        (GADGETS, "32"),
    ] * 3
    assert (REPO, "14") in serial_cycles[0]["closed reads"]
    assert [
        [(ticket.repo, ticket.ticket_id) for ticket in cycle["tickets"]]
        for cycle in serial_cycles
    ][0] == [
        (REPO, "14"),
        (LINEAR, "AUT-3"),
        (LINEAR, "AUT-1"),
        (LINEAR, "AUT-2"),
        (REPO, "12"),
        (GADGETS, "30"),
        (REPO, "13"),
        (GADGETS, "31"),
        (REPO, "17"),
    ]
    later = serial_cycles[2]["tickets"]
    assert {(ticket.repo, ticket.ticket_id) for ticket in later} == {
        (ticket.repo, ticket.ticket_id) for ticket in serial_cycles[0]["tickets"]
    }
    seventeen = next(ticket for ticket in later if ticket.ticket_id == "17")
    assert seventeen.ci[seventeen.current_head].status == "failure"


@pytest.mark.parametrize("read_workers", [1, 6])
def test_an_error_a_terminal_read_and_a_spent_budget_cost_only_their_own_tickets(
    read_workers: int,
) -> None:
    world = World(read_workers, real_clock=True, budget=0.5)
    world.widgets.failing = {"13"}
    world.gadgets.failing = set()

    def gadgets(argv: list[str], timeout: float) -> GhResult:
        if f"repos/{GADGETS}/pulls/30" in argv:
            time.sleep(timeout + 0.05)
            raise subprocess.TimeoutExpired(argv, timeout)
        return world.gadgets(argv, timeout)

    world.routes[GADGETS] = gadgets
    refs = (
        TicketRef(REPO, "12", "github"),
        TicketRef(REPO, "13", "github"),
        TicketRef(REPO, "15", "github"),
        TicketRef(GADGETS, "30", "github"),
        TicketRef(REPO, "17", "github"),
    )

    cycle = world.cycle(refs)

    assert [ticket.ticket_id for ticket in cycle["tickets"]] == ["12", "17"]
    assert world.errors == [(REPO, "13", "PollSourceError:gh api GET pulls/13 exited 1")]
    assert cycle["failure"] is not None
    assert world.terminal == [(REPO, "15", "merged")]
    assert world.deferrals == [f"tracked-read budget deferred {GADGETS} x1"]


PULL = re.compile(r"repos/acme/widgets/pulls/(\d+)")


def test_reads_starting_after_a_read_spends_the_repos_busy_time_are_deferred_unread() -> None:
    now = [0.0]
    second_in_flight = threading.Event()
    budget_spent = threading.Event()
    waits: list[bool] = []
    pulled: list[str] = []
    gh = FakeGh(FACTORY.format(tickets="github", ship="merge"))

    def runner(argv, timeout):
        number = next((m.group(1) for part in argv if (m := PULL.fullmatch(part))), None)
        if number is not None:
            pulled.append(number)
        if number == "13":
            waits.append(second_in_flight.wait(5))
            now[0] += 130.0
            budget_spent.set()
        elif number == "14":
            second_in_flight.set()
            waits.append(budget_spent.wait(5))
        return gh(argv, timeout)

    deferrals: list[str] = []
    errors: list[tuple[str, str, str]] = []
    source = LivePollSource(
        OrchConfig(
            poll_seconds=60,
            projects=(Project("acme/widgets", factory_ref="main"), Project("acme/gadgets", factory_ref="main")),
        ),
        gh_runner=runner,
        error_sink=lambda *error: errors.append(error),
        deferral_sink=deferrals.append,
        clock=lambda: now[0],
        sleep=lambda seconds: None,
        tracked_read_budget_seconds=120.0,
        read_workers=2,
    )
    source.begin_cycle()

    tracked = source.tracked_tickets(
        tuple(TicketRef("acme/widgets", str(number), "github") for number in range(12, 17))
        + (TicketRef("acme/gadgets", "30", "github"),)
    )
    source.end_cycle()

    assert waits == [True, True]
    assert sorted(set(pulled)) == ["12", "13", "14"]
    assert [(ticket.repo, ticket.ticket_id) for ticket in tracked] == [
        ("acme/widgets", "12"),
        ("acme/gadgets", "30"),
    ]
    assert errors == []
    assert deferrals == ["tracked-read budget deferred acme/widgets x4"]


def slow_thirteen(world: World, probe_seconds: float, read_seconds: float) -> Runner:
    def slow(argv: list[str], timeout: float) -> GhResult:
        if "graphql" in argv:
            duration = probe_seconds
        elif any("/13" in part or f"{13:040x}" in part for part in argv):
            duration = read_seconds
        else:
            duration = 0
        world.now += min(duration, timeout)
        if timeout < duration:
            raise subprocess.TimeoutExpired(argv, timeout)
        return world.widgets(argv, timeout)

    return slow


@pytest.mark.parametrize(
    ("budget", "probe_seconds", "read_seconds"), [(120.0, 19.0, 16.0), (10.0, 11.0, 0.0)]
)
def test_a_new_ref_is_read_before_an_older_refs_probe_spends_the_repo_budget(
    budget: float, probe_seconds: float, read_seconds: float
) -> None:
    world = World(1, budget=budget)
    old, new = (TicketRef(REPO, number, "github") for number in ("12", "13"))
    world.cycle((old,))
    world.cycle((old,))
    world.routes[REPO] = slow_thirteen(world, probe_seconds, read_seconds)

    cycle = world.cycle((old, new))

    assert [ticket.ticket_id for ticket in cycle["tickets"]] == ["13"]
    assert world.deferrals == [f"tracked-read budget deferred {REPO} x1"]
    assert cycle["tracked turns"][(REPO, "13")] > cycle["tracked turns"][(REPO, "12")]


def test_a_later_repos_rate_limit_does_not_defer_an_earlier_ref_at_one_worker() -> None:
    from tests.test_poll_source_tracked_timeout import projects

    gh = FakeGh(FACTORY.format(tickets="github", ship="merge"))
    floor = GhResult(
        1,
        "HTTP/2.0 429 Too Many Requests\r\nretry-after: 60\r\n\r\n{}",
        "gh: rate limit exceeded (HTTP 429)",
    )

    def runner(argv, timeout):
        return floor if f"repos/{GADGETS}/pulls/30" in argv else gh(argv, timeout)

    deferrals: list[str] = []
    source = LivePollSource(
        projects(REPO, GADGETS),
        gh_runner=runner,
        read_workers=1,
        deferral_sink=deferrals.append,
        environ={},
    )
    source.begin_cycle()
    found = source.tracked_tickets(
        tuple(
            TicketRef(repo, number, "github")
            for repo, number in ((REPO, "12"), (REPO, "13"), (GADGETS, "30"))
        )
    )
    with pytest.raises(PollCycleError):
        source.end_cycle()

    assert [ticket.ticket_id for ticket in found] == ["12", "13"]
    assert deferrals == []


@pytest.mark.parametrize("read_workers", [1, 6])
def test_errors_from_cold_repos_are_recorded_in_ref_order(read_workers: int) -> None:
    world = World(read_workers, seed=2640)

    cycle = world.cycle(
        (
            TicketRef(REPO, "12", "github"),
            TicketRef(REPO, "16", "github"),
            TicketRef(GADGETS, "32", "github"),
        )
    )

    assert [(repo, ticket) for repo, ticket, _ in world.errors] == [(REPO, "16"), (GADGETS, "32")]
    assert [ticket.ticket_id for ticket in cycle["tickets"]] == ["12"]


def test_cold_repos_are_read_concurrently() -> None:
    world = World(6, seed=2640)

    cycle = world.cycle((TicketRef(REPO, "12", "github"), TicketRef(GADGETS, "30", "github")))

    assert [ticket.ticket_id for ticket in cycle["tickets"]] == ["12", "30"]
    assert world.hub.most_in_flight >= 2


def quota_end_line(read_workers: int) -> str:
    world = World(read_workers)
    remaining = iter(range(5000, 0, -1))
    lock = threading.Lock()

    def counted(argv: list[str], timeout: float) -> GhResult:
        result = world.widgets(argv, timeout)
        with lock:
            left = next(remaining)
        if not result.stdout.startswith("HTTP/"):
            return result
        status, _, rest = result.stdout.partition("\r\n")
        headers = (
            f"x-ratelimit-limit: 5000\r\nx-ratelimit-remaining: {left}\r\n"
            f"x-ratelimit-reset: {int(WALL) + 3600}\r\n"
        )
        return GhResult(result.returncode, f"{status}\r\n{headers}{rest}", result.stderr, False)

    world.routes[REPO] = counted
    if read_workers > 1:
        seventeen_read = threading.Event()
        github_ticket = world.source._github_ticket

        def thirteen_last(project, factory, ticket_id, **fields):
            if ticket_id == "13":
                assert seventeen_read.wait(5)
            try:
                return github_ticket(project, factory, ticket_id, **fields)
            finally:
                if ticket_id == "17":
                    seventeen_read.set()

        world.source._github_ticket = thirteen_last
    cycle = world.cycle(tuple(TicketRef(REPO, number, "github") for number in ("12", "13", "17")))
    assert [ticket.ticket_id for ticket in cycle["tickets"]] == ["12", "13", "17"]
    return cycle["end line"]


def test_the_cycle_end_line_reports_the_latest_quota_observation() -> None:
    serial = quota_end_line(1)

    assert "core 4" in serial
    assert quota_end_line(6) == serial


SOURCE_ISSUE = f"repos/{REPO}/issues/99"


def sharing_a_source_issue(read_workers: int, serve_issue: Callable[[int, list[str]], GhResult]) -> World:
    world = World(read_workers)
    for number in ("13", "14"):
        pull_ = world.widgets.pulls[number]
        rest = pull_.rest
        pull_.rest = lambda rest=rest: dict(rest(), body="Fixes #99")
    requests = iter(range(1, 100))
    lock = threading.Lock()

    def serve(argv: list[str], timeout: float) -> GhResult:
        if SOURCE_ISSUE not in argv:
            return world.widgets(argv, timeout)
        with lock:
            request = next(requests)
        return serve_issue(request, argv)

    world.routes[REPO] = serve
    return world


@pytest.mark.parametrize("read_workers", [1, 6])
def test_a_shared_source_issue_keeps_its_newest_etag(read_workers: int) -> None:
    holder: list[World] = []

    def revision(request: int, argv: list[str]) -> GhResult:
        if request == 1:
            end = time.monotonic() + 1
            while (SOURCE_ISSUE,) not in holder[0].source._etag_cache and time.monotonic() < end:
                time.sleep(0.001)
        return GhResult(
            0, f'HTTP/2.0 200 OK\r\netag: "v{request}"\r\n\r\n{{"body":"revision {request}"}}', ""
        )

    world = sharing_a_source_issue(read_workers, revision)
    holder.append(world)

    cycle = world.cycle(tuple(TicketRef(REPO, number, "github") for number in ("12", "13", "14")))

    assert cycle["etag cache"][(SOURCE_ISSUE,)][0] == '"v2"'


@pytest.mark.parametrize("read_workers", [1, 6])
def test_a_shared_source_issue_is_read_once_then_revalidated(read_workers: int) -> None:
    statuses: list[int] = []
    arrived = threading.Semaphore(0)

    def stable(request: int, argv: list[str]) -> GhResult:
        arrived.release()
        if request == 1:
            arrived.acquire()
            arrived.acquire(timeout=0.5)
        if 'If-None-Match: "v1"' in argv:
            statuses.append(304)
            return NOT_MODIFIED
        statuses.append(200)
        return GhResult(0, 'HTTP/2.0 200 OK\r\netag: "v1"\r\n\r\n{"body":"source"}', "")

    world = sharing_a_source_issue(read_workers, stable)

    world.cycle(tuple(TicketRef(REPO, number, "github") for number in ("12", "13", "14")))

    assert statuses == [200, 304]


def two_installations_end_line(read_workers: int) -> str:
    other = "other/gadgets"
    world = World(read_workers, seed=2640)
    world.source.config = replace(
        world.source.config,
        poller_reads_app="claude-bot",
        projects=(Project(REPO, factory_ref="main"), Project(other, factory_ref="main")),
    )

    def counted(route: Runner, left: int) -> Runner:
        def read(argv: list[str], timeout: float) -> GhResult:
            result = route(argv, timeout)
            if not result.stdout.startswith("HTTP/"):
                return result
            status, _, rest = result.stdout.partition("\r\n")
            headers = (
                f"x-ratelimit-limit: 5000\r\nx-ratelimit-remaining: {left}\r\n"
                f"x-ratelimit-reset: {int(WALL) + 3600}\r\n"
            )
            return GhResult(result.returncode, f"{status}\r\n{headers}{rest}", result.stderr, False)

        return read

    world.routes[REPO] = counted(world.widgets, 1000)
    world.routes[other] = counted(Repo(other, pull(30)), 4000)
    cycle = world.cycle((TicketRef(REPO, "12", "github"), TicketRef(other, "30", "github")))
    assert [ticket.ticket_id for ticket in cycle["tickets"]] == ["12", "30"]
    return cycle["end line"]


def test_the_cycle_end_line_reports_the_most_constrained_installations_quota() -> None:
    serial = two_installations_end_line(1)

    assert "core 994/5000" in serial
    assert two_installations_end_line(6) == serial


def test_factories_and_every_probe_chunk_run_on_the_main_thread_before_any_ticket_read() -> None:
    world = World(6, seed=2640)
    main = threading.get_ident()
    events: list[tuple[str, int, bool]] = []
    lock = threading.Lock()
    world.widgets = Repo(REPO, *(pull(number) for number in range(100, 201)))

    def log(argv: list[str], timeout: float) -> GhResult:
        on_main = threading.get_ident() == main
        with lock:
            if any("contents/factory.md" in part for part in argv):
                events.append(("factory", 0, on_main))
            elif "graphql" in argv:
                events.append(("probe", sum(len(ALIAS.findall(part)) for part in argv), on_main))
            elif any(part.startswith((f"repos/{REPO}/pulls/", f"repos/{REPO}/issues/")) for part in argv):
                events.append(("pull", 0, on_main))
        return world.widgets(argv, timeout)

    world.routes[REPO] = log
    refs = tuple(TicketRef(REPO, str(number), "github") for number in range(100, 201))
    for number in (1, 2):
        events.clear()
        cycle = world.cycle(refs)

        assert len(cycle["tickets"]) == 101, f"cycle {number}"
        first_pull = next(index for index, event in enumerate(events) if event[0] == "pull")
        warm = [event for event in events if event[0] != "pull"]
        assert all(on_main for _, _, on_main in warm), f"cycle {number}: {warm}"
        assert all(event[0] == "pull" for event in events[first_pull:]), f"cycle {number}: {events}"
    assert [chunk for kind, chunk, _ in events if kind == "probe"] == [100, 1]


@pytest.mark.parametrize("read_workers", [1, 6])
def test_probe_chunks_stop_once_the_repo_budget_is_spent(read_workers: int) -> None:
    world = World(read_workers)
    world.widgets = Repo(REPO, *(pull(number) for number in range(100, 801)))
    world.routes[REPO] = world.widgets
    refs = tuple(TicketRef(REPO, str(number), "github") for number in range(100, 801))
    assert len(world.cycle(refs)["tickets"]) == 701
    probes: list[int] = []

    def slow_probes(argv: list[str], timeout: float) -> GhResult:
        if "graphql" in argv:
            world.now += 20
            probes.append(sum(len(ALIAS.findall(part)) for part in argv))
        return world.widgets(argv, timeout)

    world.routes[REPO] = slow_probes
    started = world.now + 60
    cycle = world.cycle(refs)

    assert world.now - started == 120
    assert probes == [100] * 6
    assert len(cycle["tickets"]) == 500
    assert world.deferrals == [f"tracked-read budget deferred {REPO} x201"]


@pytest.mark.parametrize("read_workers", [1, 6])
def test_a_factory_read_that_spends_the_budget_defers_instead_of_failing(
    read_workers: int,
) -> None:
    world = World(read_workers, budget=1)
    timeouts: list[float] = []

    def slow_factory(argv: list[str], timeout: float) -> GhResult:
        if any("contents/factory.md" in part for part in argv):
            timeouts.append(timeout)
            world.now += timeout
            raise subprocess.TimeoutExpired(argv, timeout)
        return world.widgets(argv, timeout)

    world.routes[REPO] = slow_factory
    cycle = world.cycle(tuple(TicketRef(REPO, number, "github") for number in ("12", "13")))

    assert timeouts == [1.0]
    assert cycle["cycle errors"] == []
    assert cycle["tickets"] == ()
    assert world.deferrals == [f"tracked-read budget deferred {REPO} x2"]


def _source_issue_pull(number: int) -> Pull:
    item = pull(number)
    rest = item.rest
    item.rest = lambda rest=rest: dict(rest(), body="Fixes #99")
    return item


def _serve_with_source_issue(repo: Repo, argv: list[str], timeout: float) -> GhResult:
    if f"repos/{repo.name}/issues/99" in argv:
        return GhResult(0, 'HTTP/2.0 200 OK\r\netag: "v1"\r\n\r\n{"body":"source"}', "")
    return repo(argv, timeout)


# The fallback repo spends the whole hold inside its budget, so the budget
# leaves it a second to spare. The independent repo has the budget less its
# slow factory read, which is shorter than the hold: a read stalled behind
# the write would be deferred.
_CACHE_WRITE_BUDGET = 2.2
_CACHE_WRITE_HOLD = 1.1
_SLOW_FACTORY_READ = 1.2


class _BlockedCacheWriter:
    def __init__(self, db: Path, hold_seconds: float = _CACHE_WRITE_HOLD) -> None:
        init = sqlite3.connect(str(db), timeout=30, isolation_level=None)
        try:
            init.execute("PRAGMA journal_mode=WAL")
        finally:
            init.close()
        self.gh_cache = GhCacheExpiries(db)
        self._writer = sqlite3.connect(
            str(db), timeout=30, isolation_level=None, check_same_thread=False
        )
        self.pull_started = threading.Event()
        self.locked = threading.Event()
        self.delete_attempted = threading.Event()
        self.released = threading.Event()
        self._hold_seconds = hold_seconds
        self.gh_cache._connection.set_trace_callback(self._trace)
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _trace(self, sql: str) -> None:
        if self.locked.is_set() and "DELETE FROM gh_cache_expiry" in sql:
            self.delete_attempted.set()

    def _run(self) -> None:
        locked = False
        try:
            if not self.pull_started.wait(5):
                return
            self._writer.execute("BEGIN IMMEDIATE")
            locked = True
            self.locked.set()
            if self.delete_attempted.wait(5):
                time.sleep(self._hold_seconds)
        finally:
            if locked:
                self._writer.execute("ROLLBACK")
            self.released.set()

    def release(self) -> None:
        self.pull_started.set()
        self.locked.set()
        self.delete_attempted.set()
        self._thread.join(timeout=5)

    def __enter__(self) -> "_BlockedCacheWriter":
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()
        self._writer.close()


def test_cli_cache_write_does_not_spend_unrelated_native_repo_budget(tmp_path: Path) -> None:
    fallback_name = "acme/fallback"
    independent_name = "acme/independent"
    fallback_repo = Repo(fallback_name, pull(12))
    independent_repo = Repo(independent_name, _source_issue_pull(30))
    comments_during_write = False
    issue_during_write = False
    deferrals: list[str] = []
    errors: list[tuple[str, str, str]] = []

    with _BlockedCacheWriter(tmp_path / "cache.db") as writer:
        class StubGitHubHttp:
            def run(self, args: list[str], account: str | None, timeout: float) -> GhResult | None:
                nonlocal comments_during_write, issue_during_write
                argv = ["gh", *args]
                if repo_of(argv) != independent_name:
                    return None
                if any("contents/factory.md" in part for part in argv):
                    time.sleep(_SLOW_FACTORY_READ)
                elif f"repos/{independent_name}/pulls/30" in argv:
                    writer.pull_started.set()
                    assert writer.delete_attempted.wait(5)
                elif any(f"repos/{independent_name}/issues/30/comments" in part for part in argv):
                    comments_during_write = not writer.released.is_set()
                elif f"repos/{independent_name}/issues/99" in argv:
                    issue_during_write = not writer.released.is_set()
                result = _serve_with_source_issue(independent_repo, argv, timeout)
                return GhResult(result.returncode, result.stdout, result.stderr, replayed=False)

            def close(self) -> None:
                pass

        def gh_runner(argv: list[str], timeout: float) -> GhResult:
            if f"repos/{fallback_name}/pulls/12" in argv:
                assert writer.locked.wait(5)
            return fallback_repo(list(argv), timeout)

        source = LivePollSource(
            OrchConfig(
                poll_seconds=60,
                projects=(
                    Project(fallback_name, factory_ref="main"),
                    Project(independent_name, factory_ref="main"),
                ),
            ),
            gh_runner=gh_runner,
            github_http=StubGitHubHttp(),
            gh_cache=writer.gh_cache,
            error_sink=lambda *error: errors.append(error),
            deferral_sink=deferrals.append,
            clock=time.monotonic,
            wall=lambda: WALL,
            sleep=lambda seconds: None,
            tracked_read_budget_seconds=_CACHE_WRITE_BUDGET,
            read_workers=2,
        )
        try:
            source.begin_cycle()
            tracked = source.tracked_tickets(
                (
                    TicketRef(fallback_name, "12", "github"),
                    TicketRef(independent_name, "30", "github"),
                )
            )
            source.end_cycle()
        finally:
            writer.release()
            source.close()

    assert writer.delete_attempted.is_set()
    assert comments_during_write
    assert issue_during_write
    assert [(ticket.repo, ticket.ticket_id) for ticket in tracked] == [
        (fallback_name, "12"),
        (independent_name, "30"),
    ]
    assert deferrals == []
    assert errors == []


def test_cli_cache_write_does_not_spend_unrelated_cli_repo_budget(tmp_path: Path) -> None:
    fallback_name = "acme/fallback"
    independent_name = "acme/independent"
    db = tmp_path / "cache.db"
    fallback_repo = Repo(fallback_name, pull(12))
    independent_repo = Repo(independent_name, _source_issue_pull(30))
    config = OrchConfig(
        poll_seconds=60,
        projects=(
            Project(fallback_name, factory_ref="main"),
            Project(independent_name, factory_ref="main"),
        ),
    )
    with LivePollSource(
        config,
        gh_runner=lambda argv, timeout: _serve_with_source_issue(
            independent_repo, list(argv), timeout
        ),
        github_http=None,
        gh_cache=GhCacheExpiries(db),
        clock=time.monotonic,
        wall=lambda: WALL,
        sleep=lambda seconds: None,
        read_workers=1,
    ) as warm:
        warm.begin_cycle()
        warm.tracked_tickets((TicketRef(independent_name, "30", "github"),))
        warm.end_cycle()

    comments_during_write = False
    issue_during_write = False
    deferrals: list[str] = []
    errors: list[tuple[str, str, str]] = []

    with _BlockedCacheWriter(db) as writer:
        def gh_runner(argv: list[str], timeout: float) -> GhResult:
            nonlocal comments_during_write, issue_during_write
            call = list(argv)
            if repo_of(call) == independent_name:
                if any("contents/factory.md" in part for part in call):
                    time.sleep(_SLOW_FACTORY_READ)
                elif f"repos/{independent_name}/pulls/30" in call:
                    writer.pull_started.set()
                    assert writer.delete_attempted.wait(5)
                elif any(f"repos/{independent_name}/issues/30/comments" in part for part in call):
                    comments_during_write = not writer.released.is_set()
                elif f"repos/{independent_name}/issues/99" in call:
                    issue_during_write = not writer.released.is_set()
                return _serve_with_source_issue(independent_repo, call, timeout)
            if f"repos/{fallback_name}/pulls/12" in call:
                assert writer.locked.wait(5)
            return fallback_repo(call, timeout)

        source = LivePollSource(
            config,
            gh_runner=gh_runner,
            github_http=None,
            gh_cache=writer.gh_cache,
            error_sink=lambda *error: errors.append(error),
            deferral_sink=deferrals.append,
            clock=time.monotonic,
            wall=lambda: WALL,
            sleep=lambda seconds: None,
            tracked_read_budget_seconds=_CACHE_WRITE_BUDGET,
            read_workers=2,
        )
        try:
            source.begin_cycle()
            tracked = source.tracked_tickets(
                (
                    TicketRef(fallback_name, "12", "github"),
                    TicketRef(independent_name, "30", "github"),
                )
            )
            source.end_cycle()
        finally:
            writer.release()
            source.close()

    assert writer.delete_attempted.is_set()
    assert comments_during_write
    assert issue_during_write
    assert [(ticket.repo, ticket.ticket_id) for ticket in tracked] == [
        (fallback_name, "12"),
        (independent_name, "30"),
    ]
    assert deferrals == []
    assert errors == []
