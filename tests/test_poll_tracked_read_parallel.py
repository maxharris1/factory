import json
import random
import re
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import pytest

from lib.dispatch.cycle_clock import CycleClock
from lib.dispatcher import TicketRef, TrackedTicket
from lib.github_actions import GhResult
from lib.orch_yml import LinearConfig, OrchConfig, Project
from lib.poll_source import HTTPResult, LivePollSource, PollCycleError
from tests.test_live_poll import FACTORY, FakeGh, linear_issue
from tests.test_poll_tracked_read_cost import (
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
