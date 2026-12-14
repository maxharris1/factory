from __future__ import annotations

from io import StringIO
from itertools import combinations
import random
from time import perf_counter

import pytest

from lib.feeder_gates import (
    ATTENTION_CLOSED,
    ATTENTION_CYCLE,
    ATTENTION_MISSING,
    GateLines,
    Holds,
    PathPolicy,
    Progress,
    Ref,
    RefStatus,
    Wait,
    blocker_waits,
)
from lib.initiative_graph import (
    DEFAULT_SEARCH_BUDGET,
    EdgeRef,
    InitiativeGraph,
    RedundantEdge,
    Ticket,
    UnorderedCollision,
    print_plan,
)


def _diamond() -> InitiativeGraph:
    return InitiativeGraph(
        (
            Ticket("base", repo="org/api", touches=("lib/base.py",)),
            Ticket("left", repo="org/api", depends_on=("base",), touches=("lib/left.py",)),
            Ticket("right", repo="org/web", depends_on=("base",), touches=("lib/right.py",)),
            Ticket("integrate", repo="org/web", depends_on=("left", "right"), touches=("lib/int.py",)),
        )
    )


def test_diamond_starts_both_branches_and_waits_for_both_before_integration() -> None:
    graph = _diamond()
    report = graph.validate()
    assert report.is_valid
    assert report.redundant_edges == ()
    assert report.unordered_collisions == ()

    start = graph.ready_set()
    assert start.eligible == ("base",)
    assert start.widest == ("base",)
    assert set(start.blocked) == {"left", "right", "integrate"}

    after_base = graph.ready_set(done=("base",))
    assert after_base.eligible == ("left", "right")
    assert after_base.widest == ("left", "right")
    assert set(after_base.blocked) == {"integrate"}

    after_left = graph.ready_set(done=("base", "left"), in_flight=("right",))
    assert after_left.eligible == ()
    assert after_left.widest == ()
    assert "integrate" in after_left.blocked
    assert "right" in after_left.blocked["integrate"].reason

    after_both = graph.ready_set(done=("base", "left", "right"))
    assert after_both.eligible == ("integrate",)
    assert after_both.widest == ("integrate",)
    assert after_both.blocked == {}


def test_dependency_waits_match_blocker_waits() -> None:
    graph = _diamond()
    refs = {ticket.id: Ref("linear", ticket.repo, ticket.id) for ticket in graph.tickets}
    gated = {
        refs[ticket.id]: GateLines(
            blocked_by=frozenset(refs[dep] for dep in ticket.depends_on),
            touches=frozenset(ticket.touches),
        )
        for ticket in graph.tickets
    }

    for done in ((), ("base",), ("base", "left"), ("base", "left", "right")):
        statuses = {
            refs[ticket.id]: RefStatus(Progress.DONE if ticket.id in done else Progress.OPEN)
            for ticket in graph.tickets
        }
        expected = {ref.key: wait for ref, wait in blocker_waits(gated, statuses).items() if ref.key not in done}
        actual = graph.ready_set(done=done)
        assert actual.blocked == expected
        expected_ready = tuple(sorted(ticket.id for ticket in graph.tickets if ticket.id not in done and ticket.id not in expected))
        assert actual.eligible == expected_ready


def test_detects_unknown_ids_and_self_edges() -> None:
    graph = InitiativeGraph(
        (
            Ticket("a", depends_on=("missing-dep", "a")),
            Ticket("b", conflicts_with=("missing-conflict", "b")),
            Ticket("c"),
        )
    )
    report = graph.validate()
    assert not report.is_valid
    assert report.has_errors
    assert report.unknown_ids == (
        EdgeRef("a", "depends_on", "missing-dep"),
        EdgeRef("b", "conflicts_with", "missing-conflict"),
    )
    assert report.self_edges == (
        EdgeRef("a", "depends_on", "a"),
        EdgeRef("b", "conflicts_with", "b"),
    )
    assert report.cycles == ()

    ready = graph.ready_set()
    assert ready.blocked["a"].attention == ATTENTION_CYCLE
    assert "c" in ready.eligible

    unknown_only = InitiativeGraph((Ticket("a", depends_on=("ghost",)), Ticket("ok")))
    assert unknown_only.ready_set().blocked["a"].attention == ATTENTION_MISSING
    assert unknown_only.ready_set().eligible == ("ok",)

    with pytest.raises(ValueError, match="unknown"):
        unknown_only.ready_layers()
    with pytest.raises(ValueError, match="unknown"):
        unknown_only.longest_dependency_chain()


def test_detects_cycles_without_treating_symmetric_conflicts_as_cycles() -> None:
    cyclic = InitiativeGraph(
        (
            Ticket("a", depends_on=("b",)),
            Ticket("b", depends_on=("c",)),
            Ticket("c", depends_on=("a",)),
            Ticket("p", depends_on=("q",)),
            Ticket("q", depends_on=("p",)),
            Ticket("solo"),
        )
    )
    report = cyclic.validate()
    assert not report.is_valid
    assert report.cycles == (("a", "b", "c", "a"), ("p", "q", "p"))

    ready = cyclic.ready_set()
    assert ready.eligible == ("solo",)
    for node in ("a", "b", "c", "p", "q"):
        assert ready.blocked[node].attention == ATTENTION_CYCLE

    with pytest.raises(ValueError, match="cycle"):
        cyclic.ready_layers()
    with pytest.raises(ValueError, match="cycle"):
        cyclic.longest_dependency_chain()

    conflict_ring = InitiativeGraph(
        (
            Ticket("x", conflicts_with=("y",)),
            Ticket("y", conflicts_with=("z",)),
            Ticket("z", conflicts_with=("x",)),
        )
    )
    ring_report = conflict_ring.validate()
    assert ring_report.is_valid
    assert ring_report.cycles == ()


def test_detects_redundant_edges_and_preserves_symmetric_conflicts() -> None:
    graph = InitiativeGraph(
        (
            Ticket("base"),
            Ticket("left", depends_on=("base",)),
            Ticket("right", depends_on=("base",)),
            Ticket("integrate", depends_on=("left", "right", "base")),
            Ticket("ordered-conflict", depends_on=("left",), conflicts_with=("base",)),
            Ticket("sib-a", conflicts_with=("sib-b",)),
            Ticket("sib-b", conflicts_with=("sib-a",)),
        )
    )
    report = graph.validate()
    assert report.is_valid
    assert report.redundant_edges == (
        RedundantEdge("integrate", "depends_on", "base", ("integrate", "left", "base")),
        RedundantEdge("ordered-conflict", "conflicts_with", "base", ("ordered-conflict", "left", "base")),
    )
    assert graph.longest_dependency_chain() == ("base", "left", "integrate")
    assert graph.ready_layers() == (
        ("base", "sib-a", "sib-b"),
        ("left", "right"),
        ("integrate", "ordered-conflict"),
    )


def test_detects_unordered_collisions_and_ignores_ordered_or_cross_repo_paths() -> None:
    graph = InitiativeGraph(
        (
            Ticket("a", repo="org/api", touches=("lib/shared.py",)),
            Ticket("b", repo="org/api", touches=("lib/shared.py",)),
            Ticket("ordered", repo="org/api", depends_on=("a",), touches=("lib/shared.py",)),
            Ticket("other-repo", repo="org/web", touches=("lib/shared.py",)),
            Ticket("dir-holder", repo="org/api", touches=("lib/sub/",)),
            Ticket("dir-child", repo="org/api", touches=("lib/sub/item.py",)),
            Ticket("cross-1", repo="org/api", conflicts_with=("cross-2",)),
            Ticket("cross-2", repo="org/web"),
            Ticket("shared-1", repo="org/api", touches=("docs/changelog.md",)),
            Ticket("shared-2", repo="org/api", touches=("docs/changelog.md",)),
        ),
        policies={"org/api": PathPolicy(shared=("docs/changelog.md",))},
    )
    report = graph.validate()
    assert report.is_valid
    pairs = {item.tickets for item in report.unordered_collisions}
    assert ("a", "b") in pairs
    assert ("b", "ordered") in pairs
    assert ("a", "ordered") not in pairs
    assert ("a", "other-repo") not in pairs
    assert ("b", "other-repo") not in pairs
    assert ("dir-child", "dir-holder") in pairs
    assert ("cross-1", "cross-2") in pairs
    assert ("shared-1", "shared-2") not in pairs
    assert all(isinstance(item, UnorderedCollision) and item.reason for item in report.unordered_collisions)


def test_shared_file_conflict_allows_either_sibling_first_and_matches_holds_collision() -> None:
    graph = InitiativeGraph(
        (
            Ticket("alpha", repo="org/app", touches=("lib/shared.py",)),
            Ticket("beta", repo="org/app", touches=("lib/shared.py",)),
            Ticket("independent", repo="org/app", touches=("lib/other.py",)),
        )
    )
    initial = graph.ready_set()
    assert initial.eligible == ("alpha", "beta", "independent")
    assert initial.widest == ("alpha", "independent")
    assert initial.widest_alternatives == (
        ("alpha", "independent"),
        ("beta", "independent"),
    )

    with_alpha = graph.ready_set(in_flight=("alpha",))
    assert with_alpha.eligible == ("independent",)
    assert with_alpha.widest == ("independent",)
    assert "beta" in with_alpha.held

    with_beta = graph.ready_set(in_flight=("beta",))
    assert with_beta.eligible == ("independent",)
    assert with_beta.widest == ("independent",)
    assert "alpha" in with_beta.held

    holds = Holds()
    holds.take(Ref("linear", "org/app", "alpha"), (), GateLines(touches=frozenset({"lib/shared.py"})))
    direct_wait = holds.collision(Ref("linear", "org/app", "beta"), GateLines(touches=frozenset({"lib/shared.py"})))
    assert with_alpha.held["beta"] == direct_wait

    assert graph.ready_set(done=("alpha",)).widest == ("beta", "independent")
    assert graph.ready_set(done=("beta",)).widest == ("alpha", "independent")


def test_symmetric_conflict_does_not_require_completion_and_blocked_path_leaves_independent_work_eligible() -> None:
    graph = InitiativeGraph(
        (
            Ticket("root-fail", repo="org/api", touches=("lib/a.py",)),
            Ticket("downstream", repo="org/api", depends_on=("root-fail",), touches=("lib/shared.py",)),
            Ticket("sibling", repo="org/api", touches=("lib/shared.py",)),
            Ticket("cross-blocked", repo="org/api", conflicts_with=("cross-free",)),
            Ticket("cross-free", repo="org/web"),
            Ticket("unrelated", repo="org/web", touches=("lib/unrelated.py",)),
        )
    )
    ready = graph.ready_set(blocked=("root-fail", "cross-blocked"))
    assert ready.eligible == ("cross-free", "sibling", "unrelated")
    assert ready.widest == ("cross-free", "sibling", "unrelated")
    assert ready.blocked["downstream"].attention == ATTENTION_CLOSED
    assert ready.held == {}


def test_widest_ready_set_prefers_more_parallel_leaves_over_single_hub_and_honors_path_policy() -> None:
    hub_and_leaves = InitiativeGraph(
        (
            Ticket("a-hub", repo="org/app", touches=("lib/",)),
            Ticket("b-leaf", repo="org/app", touches=("lib/b.py",)),
            Ticket("c-leaf", repo="org/app", touches=("lib/c.py",)),
        )
    )
    ready = hub_and_leaves.ready_set()
    assert ready.eligible == ("a-hub", "b-leaf", "c-leaf")
    assert ready.widest == ("b-leaf", "c-leaf")
    assert ready.widest_alternatives == (("b-leaf", "c-leaf"),)
    greedy = hub_and_leaves.ready_set(search_budget=0)
    assert greedy.explored == 0
    assert not greedy.optimal
    assert greedy.widest == ("a-hub",)

    multi_holder = InitiativeGraph(
        (
            Ticket("t1", repo="org/app", touches=("lib/a.py",)),
            Ticket("t2", repo="org/app", touches=("lib/a.py",)),
            Ticket("t3", repo="org/app", touches=("lib/a.py",)),
            Ticket("x1", repo="org/app", touches=("lib/lock.sql",)),
            Ticket("x2", repo="org/app", touches=("lib/lock.sql",)),
        ),
        policies={"org/app": PathPolicy(exclusive=("lib/lock.sql",), max_holders=2)},
    )
    mh = multi_holder.ready_set()
    assert mh.eligible == ("t1", "t2", "t3", "x1", "x2")
    assert len(mh.widest) == 3
    assert set(mh.widest) & {"t1", "t2", "t3"} == {"t1", "t2"}
    assert len(set(mh.widest) & {"x1", "x2"}) == 1

    mh_busy = multi_holder.ready_set(in_flight=("t1", "t2"))
    assert "t3" in mh_busy.held
    assert mh_busy.eligible == ("x1", "x2")


def test_operator_priority_stays_separate_from_prerequisites() -> None:
    graph = InitiativeGraph(
        (
            Ticket("low-pri-root", priority=100),
            Ticket("high-pri-child", depends_on=("low-pri-root",), priority=1),
            Ticket("medium-independent", priority=50),
        )
    )
    ready = graph.ready_set()
    assert ready.eligible == ("low-pri-root", "medium-independent")
    assert ready.widest == ("low-pri-root", "medium-independent")
    assert "high-pri-child" in ready.blocked
    assert tuple(t.priority for t in graph.tickets) == (100, 1, 50)


def test_longest_dependency_chain_ready_layers_and_printed_plan() -> None:
    graph = InitiativeGraph(
        (
            Ticket("base", repo="org/api", touches=("lib/base.py",)),
            Ticket("a1", repo="org/api", depends_on=("base",), touches=("lib/shared.py",)),
            Ticket("a2", repo="org/api", depends_on=("a1",), touches=("lib/a2.py",)),
            Ticket("b1", repo="org/api", depends_on=("base",), touches=("lib/shared.py",)),
            Ticket("integrate", repo="org/web", depends_on=("a2", "b1"), touches=("lib/int.py",)),
        )
    )
    assert graph.longest_dependency_chain() == ("base", "a1", "a2", "integrate")
    assert graph.ready_layers() == (
        ("base",),
        ("a1", "b1"),
        ("a2",),
        ("integrate",),
    )

    stream = StringIO()
    rendered = print_plan(graph, done=("base",), file=stream)
    assert stream.getvalue() == rendered + "\n"
    assert "Longest dependency chain (4): base -> a1 -> a2 -> integrate" in rendered
    assert "Layer 0: base" in rendered
    assert "Layer 1: a1, b1" in rendered
    assert "Layer 2: a2" in rendered
    assert "Layer 3: integrate" in rendered
    assert "a1 <-> b1" in rendered
    assert "Eligible: a1, b1" in rendered
    assert "Widest safe ready set:" in rendered


def test_rejects_duplicate_invalid_inputs_and_caller_mutation() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        InitiativeGraph((Ticket("a"), Ticket("a")))
    with pytest.raises(ValueError, match="id"):
        Ticket("  ")
    with pytest.raises(ValueError, match="repo"):
        Ticket("a", repo="  ")

    deps = ["a"]
    tickets = [Ticket("a"), Ticket("b", depends_on=deps)]
    graph = InitiativeGraph(tickets)
    deps.clear()
    tickets.clear()
    assert graph.longest_dependency_chain() == ("a", "b")

    with pytest.raises(ValueError, match="unknown"):
        graph.ready_set(done=("ghost",))
    with pytest.raises(ValueError, match="multiple states"):
        graph.ready_set(done=("a",), in_flight=("a",))
    with pytest.raises(ValueError, match="search_budget"):
        graph.ready_set(search_budget=-1)


def test_empty_graph_duplicate_dependency_and_error_plan_formatting() -> None:
    empty = InitiativeGraph(())
    assert empty.validate().is_valid
    assert empty.ready_layers() == ()
    assert empty.longest_dependency_chain() == ()
    assert empty.ready_set().widest == ()
    assert "Longest dependency chain (0): (none)" in empty.format_plan()

    dup = InitiativeGraph((Ticket("a"), Ticket("b", depends_on=("a", "a"))))
    assert dup.validate().redundant_edges == (RedundantEdge("b", "depends_on", "a", ("b", "a")),)

    broken = InitiativeGraph((Ticket("a", depends_on=("b",)), Ticket("b", depends_on=("a",)), Ticket("c")))
    rendered = broken.format_plan()
    assert "Validation errors:" in rendered
    assert "cycle: a -> b -> a" in rendered
    assert "Longest dependency chain: unavailable" in rendered
    assert "Eligible: c" in rendered


def _replay_batch(
    graph: InitiativeGraph,
    batch: tuple[str, ...],
    *,
    in_flight: tuple[str, ...] = (),
) -> Wait | None:
    refs = {ticket.id: Ref("linear", ticket.repo, ticket.id) for ticket in graph.tickets}
    lines = {
        ticket.id: GateLines(
            touches=frozenset(ticket.touches),
            conflicts_with=frozenset(refs[other] for other in ticket.conflicts_with if other in refs and other != ticket.id),
        )
        for ticket in graph.tickets
    }
    holds = Holds(policies=graph.policies)
    for tid in sorted(in_flight):
        holds.take(refs[tid], (), lines[tid])
    for tid in batch:
        wait = holds.collision(refs[tid], lines[tid])
        if wait is not None:
            return wait
        holds.take(refs[tid], (), lines[tid])
    return None


def _exhaustive_widest(
    graph: InitiativeGraph,
    eligible: tuple[str, ...],
    *,
    in_flight: tuple[str, ...] = (),
) -> tuple[tuple[str, ...], ...]:
    admissible: list[tuple[str, ...]] = []
    for size in range(len(eligible) + 1):
        for batch in combinations(eligible, size):
            forward = _replay_batch(graph, batch, in_flight=in_flight) is None
            reverse = _replay_batch(graph, tuple(reversed(batch)), in_flight=in_flight) is None
            assert forward == reverse
            if forward:
                admissible.append(batch)
    max_size = max(len(batch) for batch in admissible)
    return tuple(sorted(batch for batch in admissible if len(batch) == max_size))


def test_search_budget_is_shared_and_plans_disclose_unproved_optimality() -> None:
    graph = InitiativeGraph(
        (
            Ticket("a", touches=("x",)),
            Ticket("b", touches=("x",)),
            Ticket("c", touches=("y",)),
            Ticket("d", touches=("y",)),
            Ticket("e"),
        )
    )
    ready = graph.ready_set(search_budget=4)
    assert ready.explored == 4
    assert not ready.optimal
    assert ready.widest == ("a", "c", "e")
    assert _replay_batch(graph, ready.widest) is None
    stream = StringIO()
    plan = print_plan(graph, file=stream, search_budget=4)
    assert plan == graph.format_plan(search_budget=4)
    assert "Safe ready set (optimality not proved): a, c, e" in stream.getvalue()
    assert "Widest" not in plan
    exact = graph.ready_set()
    assert exact.optimal
    assert graph.ready_set(search_budget=exact.explored) == exact


@pytest.mark.parametrize("shape", ["chain", "dense"])
def test_connected_portfolio_search_budget(shape: str) -> None:
    tickets = tuple(
        Ticket(f"t{i:03}", touches=(f"f{i}.py", f"f{i+1}.py") if shape == "chain" else ("busy.py",))
        for i in range(110)
    )
    policies = {"default": PathPolicy(max_holders=3)} if shape == "dense" else {}
    in_flight = ("t109",) if shape == "dense" else ()
    runs = []
    for order in (tickets, tickets, tickets[::-1]):
        graph = InitiativeGraph(order, policies=policies)
        start = perf_counter()
        ready = graph.ready_set(in_flight=in_flight)
        elapsed = perf_counter() - start
        print(f"{shape} {elapsed:.4f}s explored={ready.explored} width={len(ready.widest)} optimal={ready.optimal}")
        assert ready.explored == DEFAULT_SEARCH_BUDGET
        assert not ready.optimal
        assert len(ready.widest) == (55 if shape == "chain" else 2)
        for batch in ready.widest_alternatives:
            assert _replay_batch(graph, batch, in_flight=in_flight) is None
        runs.append(ready)
    assert runs[0] == runs[1] == runs[2]


def test_interleaved_components_keep_first_32_exhaustive_alternatives() -> None:
    tickets = tuple(Ticket(f"t{i:02}", touches=(f"f{i % 3}",)) for i in range(12))
    graph = InitiativeGraph(tickets)
    expected = _exhaustive_widest(graph, tuple(ticket.id for ticket in tickets))
    assert len(expected) == 64
    assert graph.ready_set().widest_alternatives == expected[:32]


def test_in_flight_directory_capacity_admits_one_sibling_and_releases_when_parent_completes() -> None:
    graph = InitiativeGraph(
        (
            Ticket("a", repo="org/app", touches=("lib/x/",)),
            Ticket("b", repo="org/app", touches=("lib/y/",)),
            Ticket("c", repo="org/app", touches=("lib/",)),
        ),
        policies={"org/app": PathPolicy(max_holders=2)},
    )

    with_parent = graph.ready_set(in_flight=("c",))
    assert with_parent.eligible == ("a", "b")
    assert with_parent.held == {}
    assert with_parent.widest == ("a",)
    assert with_parent.widest_alternatives == (("a",), ("b",))
    assert _replay_batch(graph, ("a", "b"), in_flight=("c",)) is not None
    for batch in with_parent.widest_alternatives:
        assert _replay_batch(graph, batch, in_flight=("c",)) is None

    released = graph.ready_set(done=("c",))
    assert released.eligible == ("a", "b")
    assert released.widest == ("a", "b")
    assert released.widest_alternatives == (("a", "b"),)
    assert _replay_batch(graph, released.widest) is None

    parent_blocked = graph.ready_set(blocked=("c",))
    assert parent_blocked.eligible == ("a", "b")
    assert parent_blocked.widest == ("a", "b")
    assert _replay_batch(graph, parent_blocked.widest) is None

    coupled = InitiativeGraph(
        (
            Ticket("a", repo="org/app", touches=("lib/x/",), conflicts_with=("d",)),
            Ticket("b", repo="org/app", touches=("lib/y/",)),
            Ticket("c", repo="org/app", touches=("lib/",)),
            Ticket("d", repo="org/web", touches=("web/app.ts",)),
        ),
        policies={"org/app": PathPolicy(max_holders=2)},
    )
    coupled_ready = coupled.ready_set(in_flight=("c",))
    assert coupled_ready.eligible == ("a", "b", "d")
    assert coupled_ready.widest == ("b", "d")
    assert coupled_ready.widest_alternatives == (("b", "d"),)
    assert _replay_batch(coupled, coupled_ready.widest, in_flight=("c",)) is None


def test_widest_ready_set_matches_exhaustive_holds_oracle_on_generated_cases() -> None:
    rng = random.Random(5026)
    repos = ("org/app", "org/web")
    path_pool = (
        "lib/",
        "lib/x/",
        "lib/y/",
        "lib/x/a.py",
        "lib/y/b.py",
        "lib/sub/",
        "lib/sub/secret.py",
        "lib/shared.py",
        "lib/common/",
        "lib/common/util.py",
        "lib/lock.sql",
        "app/main.py",
    )
    shared_choices = ((), ("lib/shared.py",), ("lib/common/",), ("lib/x/",))
    exclusive_choices = ((), ("lib/lock.sql",), ("lib/sub/secret.py",), ("lib/x/",))

    curated_cases = (
        (
            InitiativeGraph(
                (
                    Ticket("c1", repo="org/app", touches=("lib/",)),
                    Ticket("c2", repo="org/app", touches=("lib/sub/",)),
                    Ticket("a", repo="org/app", touches=("lib/a.py",)),
                    Ticket("b", repo="org/app", touches=("lib/sub/b.py",)),
                    Ticket("d", repo="org/app", touches=("lib/sub/d.py",)),
                ),
                policies={"org/app": PathPolicy(max_holders=3)},
            ),
            (),
            ("c1", "c2"),
            (),
        ),
        (
            InitiativeGraph(
                (
                    Ticket("c", repo="org/app", touches=("lib/",)),
                    Ticket("a", repo="org/app", touches=("lib/x/",)),
                    Ticket("b", repo="org/app", touches=("lib/y/",)),
                    Ticket("s", repo="org/app", touches=("lib/shared.py",)),
                ),
                policies={
                    "org/app": PathPolicy(
                        shared=("lib/shared.py",),
                        exclusive=("lib/x/",),
                        max_holders=2,
                    )
                },
            ),
            (),
            ("c",),
            (),
        ),
        (
            InitiativeGraph(
                (
                    Ticket("c", repo="org/app", touches=("lib/",)),
                    Ticket("a", repo="org/app", touches=("lib/x/",)),
                    Ticket("b", repo="org/app", touches=("lib/y/",)),
                ),
                policies={"org/app": PathPolicy(shared=("lib/x/",), max_holders=2)},
            ),
            (),
            ("c",),
            (),
        ),
    )

    generated_cases: list[tuple[InitiativeGraph, tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = list(
        curated_cases
    )
    for _ in range(120):
        ticket_count = rng.randint(4, 6)
        ids = tuple(f"t{idx}" for idx in range(ticket_count))
        policies = {
            repo: PathPolicy(
                shared=rng.choice(shared_choices),
                exclusive=rng.choice(exclusive_choices),
                max_holders=rng.choice((1, 2, 3)),
            )
            for repo in repos
        }
        tickets: list[Ticket] = []
        for idx, tid in enumerate(ids):
            repo = repos[0] if rng.random() < 0.75 else repos[1]
            touches = tuple(rng.sample(path_pool, k=rng.randint(0, 2)))
            others = [other for other in ids if other != tid]
            conflicts = tuple(other for other in others if rng.random() < 0.12)
            deps = tuple(other for other in ids[:idx] if rng.random() < 0.08)
            tickets.append(
                Ticket(tid, repo=repo, depends_on=deps, touches=touches, conflicts_with=conflicts)
            )
        pool = list(ids)
        rng.shuffle(pool)
        in_flight_count = rng.randint(0, min(2, ticket_count - 1))
        in_flight = tuple(sorted(pool[:in_flight_count]))
        rest = pool[in_flight_count:]
        done_count = rng.randint(0, min(1, len(rest)))
        done = tuple(sorted(rest[:done_count]))
        blocked_pool = rest[done_count:]
        blocked = (blocked_pool[0],) if blocked_pool and rng.random() < 0.25 else ()
        generated_cases.append((InitiativeGraph(tickets, policies=policies), done, in_flight, blocked))

    for graph, done, in_flight, blocked in generated_cases:
        ready = graph.ready_set(done=done, in_flight=in_flight, blocked=blocked)
        for batch in ready.widest_alternatives:
            assert _replay_batch(graph, batch, in_flight=in_flight) is None
        expected_alternatives = _exhaustive_widest(graph, ready.eligible, in_flight=in_flight)
        assert ready.optimal
        assert ready.widest_alternatives == expected_alternatives
        assert ready.widest == expected_alternatives[0]
        reversed_graph = InitiativeGraph(graph.tickets[::-1], policies=graph.policies)
        assert reversed_graph.ready_set(done=done, in_flight=in_flight, blocked=blocked) == ready
