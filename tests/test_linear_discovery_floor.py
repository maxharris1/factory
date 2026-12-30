import json
from dataclasses import replace

import pytest

from lib.dispatcher import LINEAR_HANDOFF_QUERY, TicketRef
from lib.intake_live import (
    LINEAR_ASSIGNED_INTAKE_QUERY,
    LINEAR_INTAKE_MAX_PAGES,
    LINEAR_INTAKE_QUERY,
    LinearIntakeClient,
)
from lib.orch_yml import LINEAR_POLL_SECONDS
from lib.poll_source import (
    LINEAR_COMPLEXITY_PER_HOUR,
    LINEAR_REQUESTS_PER_HOUR,
    LINEAR_SHARE,
    HTTPResult,
    PollSourceError,
    _linear_request_complexity,
)
from tests.test_live_poll import linear_search_page, linear_states_page
from tests.test_live_poll_no_webhook import REPO, Clock, issue, source_for
from tests.test_live_poll_webhook import FakeDirty, webhook_config

TRACKED = tuple(f"AUT-{number:04d}" for number in range(1, 41))
FED = "AUT-9001"
DIRTY = tuple(f"AUT-{number}" for number in range(5000, 5100))
REQUEST_LIMIT = (
    int(LINEAR_REQUESTS_PER_HOUR * LINEAR_SHARE) * LINEAR_POLL_SECONDS // 3600
)
COMPLEXITY_LIMIT = (
    int(LINEAR_COMPLEXITY_PER_HOUR * LINEAR_SHARE) * LINEAR_POLL_SECONDS // 3600
)


class Linear:
    def __init__(self) -> None:
        self.by_key = {}
        for identifier in (*TRACKED, FED, *DIRTY):
            value = issue(identifier)
            self.by_key[value["id"]] = value
            self.by_key[identifier] = value
        self.requests: list[dict] = []

    def __call__(self, url, headers, body, timeout):
        del url, headers, timeout
        request = json.loads(body)
        self.requests.append(request)
        if request["query"].startswith("query FactoryStates"):
            return linear_states_page(request["variables"])
        if request["query"].startswith("query FactoryPoll"):
            return linear_search_page([])
        if intake_read(request):
            page = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
            return HTTPResult(200, json.dumps({"data": {"issues": page}}))
        found = self.by_key.get(request["variables"]["id"])
        return HTTPResult(200, json.dumps({"data": {"issue": found}}))

    def take(self) -> list[dict]:
        taken, self.requests = self.requests, []
        return taken


def intake_read(request: dict) -> bool:
    return request["query"] in (LINEAR_INTAKE_QUERY, LINEAR_ASSIGNED_INTAKE_QUERY)


def tracked_read(request: dict) -> bool:
    return request["query"].startswith("query FactoryStates") or (
        request["variables"].get("id") in TRACKED
    )


def run(seconds: int, order: str, cycles: int) -> list[tuple[bool, list[dict]]]:
    linear = Linear()
    clock = Clock()
    source, _gh = source_for(
        replace(webhook_config(), poll_seconds=seconds), linear, clock=clock
    )
    dirty = FakeDirty()
    for index, identifier in enumerate(DIRTY):
        dirty.add(f"id-{identifier}", identifier, float(index))
    source.linear_dirty = dirty
    source.active_tickets = lambda: frozenset((REPO, ticket) for ticket in TRACKED)
    refs = tuple(TicketRef(REPO, ticket, "linear") for ticket in TRACKED)

    def feed() -> None:
        with source.discovery():
            try:
                source.fresh_ticket(TicketRef(REPO, FED, "linear"))
            except PollSourceError:
                pass

    def candidates() -> None:
        source.linear_candidates(
            LINEAR_HANDOFF_QUERY, exclude=frozenset(TRACKED), reserve=len(refs)
        )

    def tracked() -> None:
        source.tracked_tickets(refs)

    steps = {
        "poll-order": (feed, candidates, tracked),
        "tracked-first": (tracked, candidates),
    }[order]
    observed = []
    for _ in range(cycles):
        source.begin_cycle()
        due = source._linear_due
        source.linear_states(refs)
        for step in steps:
            step()
        source.end_cycle()
        observed.append((due, linear.take()))
        clock.now += seconds
    return observed


def windows(observed: list[tuple[bool, list[dict]]]) -> list[list[dict]]:
    grouped: list[list[dict]] = []
    for due, requests in observed:
        if due:
            grouped.append([])
        grouped[-1].extend(requests)
    return grouped


@pytest.mark.parametrize("order", ["poll-order", "tracked-first"])
@pytest.mark.parametrize("seconds", [30, 60])
def test_discovery_reads_every_linear_cycle_under_tracked_overload(
    seconds: int, order: str
) -> None:
    observed = run(seconds, order, 6)
    due_cycles = [requests for due, requests in observed if due]

    assert len(due_cycles) == 6 * seconds // LINEAR_POLL_SECONDS
    for index, requests in enumerate(due_cycles):
        tracked = [request for request in requests if tracked_read(request)]
        discovery = [request for request in requests if not tracked_read(request)]
        assert len(tracked) >= 1, f"Linear cycle {index} read no tracked ticket"
        assert len(discovery) >= 1, f"Linear cycle {index} made no discovery read"
    assert sum(tracked_read(r) for r in due_cycles[0]) < len(TRACKED) + 1


@pytest.mark.parametrize("order", ["poll-order", "tracked-first"])
@pytest.mark.parametrize("seconds", [30, 60])
def test_window_total_never_exceeds_share(seconds: int, order: str) -> None:
    grouped = windows(run(seconds, order, 10))

    assert len(grouped) == 10 * seconds // LINEAR_POLL_SECONDS
    for requests in grouped:
        assert len(requests) <= REQUEST_LIMIT
        assert (
            sum(_linear_request_complexity(request["query"]) for request in requests)
            <= COMPLEXITY_LIMIT
        )
    assert max(len(requests) for requests in grouped) >= REQUEST_LIMIT - 2


@pytest.mark.parametrize(
    ("fresh_reads", "intake_first"), [(3, True), (4, False)], ids=["intake-first", "fresh-first"]
)
def test_identical_allowlists_leave_room_for_dirty_discovery(
    fresh_reads: int, intake_first: bool
) -> None:
    assert (REQUEST_LIMIT, COMPLEXITY_LIMIT, LINEAR_INTAKE_MAX_PAGES) == (20, 25_000, 40)
    pending, *others = DIRTY
    linear = Linear()
    clock = Clock()
    source, _gh = source_for(replace(webhook_config(), poll_seconds=30), linear, clock=clock)
    dirty = FakeDirty()
    dirty.add(f"id-{pending}", pending, 0.0)
    source.linear_dirty = dirty
    source.active_tickets = lambda: frozenset((REPO, ticket) for ticket in TRACKED)
    refs = tuple(TicketRef(REPO, ticket, "linear") for ticket in TRACKED)
    projects = [f"proj-{number}" for number in range(7)]
    allowlists = {project: frozenset({"user-1", "user-2"}) for project in projects[1:]}
    client = LinearIntakeClient(source, dict.fromkeys(projects, REPO))

    def intake() -> None:
        assert client.linear_intake(frozenset(projects), "In Progress", allowlists) == []

    def fresh() -> None:
        for identifier in others[:fresh_reads]:
            assert source.fresh_ticket(TicketRef(REPO, identifier, "linear")) is not None

    windows_read = []
    for _ in range(10):
        source.begin_cycle()
        if source._linear_due:
            source.linear_states(refs)
            with source.discovery():
                source.reserve_tracked_linear(len(refs))
                for step in (intake, fresh) if intake_first else (fresh, intake):
                    step()
            source.linear_candidates(
                LINEAR_HANDOFF_QUERY, exclude=frozenset(TRACKED), reserve=len(refs)
            )
            source.tracked_tickets(refs)
            windows_read.append(linear.take())
        source.end_cycle()
        clock.now += 30

        assert dirty.acked[:1] == [[f"id-{pending}"]]

    assert len(windows_read) == 5
    dirty_reads = [
        sum(request["variables"].get("id") == f"id-{pending}" for request in requests)
        for requests in windows_read
    ]
    assert dirty_reads == [1, 0, 0, 0, 0]
    for requests in windows_read:
        assert sum(map(intake_read, requests)) == 2
        assert any(request["variables"].get("id") in TRACKED for request in requests)
        assert len(requests) <= REQUEST_LIMIT
        assert (
            sum(_linear_request_complexity(request["query"]) for request in requests)
            <= COMPLEXITY_LIMIT
        )


def test_cold_intake_finishes_paginated_histories_across_budget_windows(monkeypatch):
    from lib.intake_live import LINEAR_HISTORY_QUERY
    from tests.test_intake_live import linear_node

    class LongHistory(Linear):
        def __call__(self, url, headers, body, timeout):
            request = json.loads(body)
            query = request["query"]
            if query not in (LINEAR_ASSIGNED_INTAKE_QUERY, LINEAR_HISTORY_QUERY):
                return super().__call__(url, headers, body, timeout)
            self.requests.append(request)
            if query == LINEAR_HISTORY_QUERY:
                identifier = request["variables"]["issue"]
                issue = {"id": identifier, "updatedAt": version, "history": {
                    "nodes": [{"createdAt": version, "toState": {"name": "In Progress"},
                               "actor": {"id": "other" if identifier == "uuid-109" else "max"}}],
                    "pageInfo": {"hasNextPage": False}}}
                return HTTPResult(200, json.dumps({"data": {"issue": issue}}))
            nodes = []
            for number in range(101, 110):
                node = linear_node(number)
                node.update(updatedAt=version, project={"id": "proj-1"}, assignee={"id": "user-1"})
                node["history"]["pageInfo"] = {"hasNextPage": True, "endCursor": "more"}
                nodes.append(node)
            return HTTPResult(200, json.dumps({"data": {"issues": {"nodes": nodes}}}))

    version = "2026-12-01T00:00:00Z"
    linear, clock = LongHistory(), Clock()
    # Each discovery is 60s apart. All three span more than one idle timeout.
    monkeypatch.setattr("lib.intake_live._HISTORY_TTL", 90)
    from types import SimpleNamespace
    monkeypatch.setattr("lib.intake_live.time", SimpleNamespace(monotonic=clock))
    source, _ = source_for(replace(webhook_config(), poll_seconds=30), linear, clock=clock)
    source.linear_dirty = FakeDirty()
    source.active_tickets = lambda: frozenset((REPO, ticket) for ticket in TRACKED)
    refs = tuple(TicketRef(REPO, ticket, "linear") for ticket in TRACKED)
    projects = [f"proj-{i}" for i in range(7)]
    allowed = {project: frozenset({"user-1"}) for project in projects[1:]}
    client = LinearIntakeClient(source, dict.fromkeys(projects, REPO))
    counts = []
    for _ in range(5):
        source.begin_cycle()
        source.linear_states(refs)
        if source._linear_due:
            with source.discovery():
                source.reserve_tracked_linear(len(refs))
                try:
                    items = client.linear_intake(frozenset(projects), "In Progress", allowed)
                except PollSourceError as exc:
                    assert "budget is exhausted" in str(exc)
                    counts.append(0)
                else:
                    assert len(items) == 9 and items[-1].applied_by == "other"
                    counts.append(len(items))
            source.linear_candidates(LINEAR_HANDOFF_QUERY, exclude=frozenset(TRACKED), reserve=len(refs))
        source.tracked_tickets(refs)
        source.end_cycle()
        requests = linear.take()
        if any(intake_read(r) for r in requests):
            assert sum(map(intake_read, requests)) == 2
            if len(counts) == 3:
                assert all(r["query"] != LINEAR_HISTORY_QUERY for r in requests)
            assert any(r["variables"].get("id") in TRACKED for r in requests)
        assert source._linear_requests <= REQUEST_LIMIT
        assert source._linear_complexity <= COMPLEXITY_LIMIT
        clock.now += 30
    assert counts == [0, 9, 9]
