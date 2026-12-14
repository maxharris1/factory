from __future__ import annotations

from io import StringIO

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
    blocker_waits,
)
from lib.initiative_graph import (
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

