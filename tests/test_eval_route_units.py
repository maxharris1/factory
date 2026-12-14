import itertools
import json
import random
from dataclasses import replace
from typing import Any, cast

import pytest

from lib import eval_route_units
from lib.eval_route_units import (
    CostTotals,
    EvalRouteUnitsError,
    RouteRow,
    UnitCounts,
)

REPO_A = "acme/alpha"
REPO_B = "acme/beta"


def _row(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "project": REPO_A,
        "work_key": "101",
        "assigned_route": "claude/opus",
        "executed_route": "claude/opus",
        "status": "complete",
    }
    base.update(overrides)
    return base


def _initiative_fixture() -> list[dict[str, object]]:
    return [
        {
            "event_id": "e-plan",
            "project": REPO_A,
            "work_key": "100",
            "initiative_id": "init-1",
            "work_kind": "split-parent",
            "attempt_id": "a-plan",
            "role": "plan",
            "at": 1,
            "assigned_route": "claude/opus",
            "assigned_arm": "treatment",
            "executed_route": "claude/opus",
            "status": "complete",
            "cost_usd": 0.25,
            "tokens_in": 800,
            "tokens_out": 200,
            "active_seconds": 15.0,
            "queue_seconds": 5.0,
        },
        {
            "event_id": "e-s1",
            "project": REPO_A,
            "work_key": "101",
            "parent_id": "100",
            "initiative_id": "init-1",
            "work_kind": "sibling",
            "attempt_id": "a-101",
            "role": "build",
            "at": 10,
            "assigned_route": "claude/opus",
            "assigned_arm": "treatment",
            "executed_route": "claude/opus",
            "status": "complete",
            "cost_usd": 1.00,
            "tokens": 4000,
            "active_seconds": 60.0,
            "queue_seconds": 4.0,
        },
        {
            "event_id": "e-s2-try1",
            "project": REPO_A,
            "work_key": "102",
            "parent_id": "100",
            "work_kind": "sibling",
            "attempt_id": "a-102-1",
            "attempt": 1,
            "role": "build",
            "at": 20,
            "assigned_route": "claude/opus",
            "assigned_arm": "treatment",
            "executed_route": "claude/opus",
            "status": "failed",
            "cost_usd": 0.50,
            "tokens": 2000,
            "active_seconds": 30.0,
            "queue_seconds": 3.0,
        },
        {
            "event_id": "e-s2-try2",
            "project": REPO_A,
            "work_key": "102",
            "parent_id": "100",
            "work_kind": "sibling",
            "attempt_id": "a-102-2",
            "attempt": 2,
            "role": "build",
            "at": 30,
            "assigned_route": "codex/gpt-5",
            "executed_route": "codex/gpt-5",
            "fallback": True,
            "status": "complete",
            "cost_usd": 0.75,
            "tokens": 3000,
            "active_seconds": 45.0,
            "queue_seconds": 2.0,
        },
        {
            "event_id": "e-s3",
            "project": REPO_A,
            "work_key": "103",
            "parent_id": "100",
            "work_kind": "sibling",
            "attempt_id": "a-103",
            "role": "build",
            "at": 40,
            "assigned_route": "claude/opus",
            "executed_route": "claude/opus",
            "status": "delivered",
            "cost_usd": 1.10,
            "tokens": 4200,
            "active_seconds": 55.0,
            "queue_seconds": 1.0,
        },
        {
            "event_id": "e-s4",
            "project": REPO_A,
            "work_key": "104",
            "parent_id": "100",
            "work_kind": "sibling",
            "attempt_id": "a-104",
            "role": "build",
            "at": 50,
            "assigned_route": "claude/opus",
            "executed_route": "claude/opus",
            "status": "merged",
            "cost_usd": 0.90,
            "tokens": 3800,
            "active_seconds": 50.0,
            "queue_seconds": 2.0,
        },
        {
            "event_id": "e-s5",
            "project": REPO_A,
            "work_key": "105",
            "parent_id": "100",
            "work_kind": "sibling",
            "attempt_id": "a-105",
            "role": "build",
            "at": 60,
            "assigned_route": "claude/opus",
            "executed_route": "claude/opus",
            "status": "done",
            "cost_usd": 1.20,
            "tokens": 4500,
            "active_seconds": 70.0,
            "queue_seconds": 3.0,
        },
        {
            "event_id": "e-r1",
            "project": REPO_A,
            "work_key": "201",
            "repair_of": "103",
            "work_kind": "repair",
            "attempt_id": "a-201",
            "role": "build",
            "at": 70,
            "executed_route": "codex/gpt-5",
            "fallback": True,
            "status": "complete",
            "cost_usd": 0.40,
            "tokens": 1500,
            "active_seconds": 20.0,
            "queue_seconds": 1.0,
        },
        {
            "event_id": "e-r2",
            "project": REPO_A,
            "work_key": "202",
            "repair_of": "201",
            "work_kind": "repair",
            "attempt_id": "a-202",
            "role": "build",
            "at": 80,
            "executed_route": "claude/opus",
            "status": "complete",
            "cost_usd": 0.60,
            "tokens": 2500,
            "active_seconds": 35.0,
            "queue_seconds": 2.0,
        },
    ]


def test_initiative_with_five_siblings_retry_and_two_repairs_is_one_unit_preserving_assignment():
    rows = _initiative_fixture()
    lifecycle_duplicate = {
        **rows[1],
        "event_id": "e-s1-start",
        "at": 5,
        "status": "running",
        "cost_usd": None,
        "tokens": None,
        "active_seconds": None,
        "queue_seconds": None,
    }
    report = eval_route_units.build([*rows, lifecycle_duplicate])

    assert report.effective_units == 1
    assert report.counts == UnitCounts(assigned=1, executed=1, complete=1, pending=0, lost=0, unknown=0)
    assert len(report.units) == 1

    unit = report.units[0]
    assert unit.project == REPO_A
    assert unit.allocation_key == "initiative:init-1"
    assert unit.assigned_route == "claude/opus"
    assert unit.assigned_arm == "treatment"
    assert unit.executed_routes == ("claude/opus", "codex/gpt-5")
    assert unit.executed_path == "claude/opus -> codex/gpt-5"
    assert unit.fell_back is True
    assert unit.status == "complete"
    assert unit.distinct_attempts == 9
    assert unit.retries == 1
    assert unit.repairs == 2
    assert unit.costs == CostTotals(
        distinct_attempts=9,
        cost_usd=6.7,
        cost_usd_missing=0,
        tokens=26500,
        tokens_missing=0,
        active_seconds=380.0,
        active_seconds_missing=0,
        queue_seconds=23.0,
        queue_seconds_missing=0,
    )
    assert set(report.by_assigned_route) == {"claude/opus"}
    assert report.by_assigned_route["claude/opus"].counts == UnitCounts(
        assigned=1, executed=1, complete=1, pending=0, lost=0, unknown=0
    )
    assert report.by_assigned_route["claude/opus"].fallback_units == 1
    assert set(report.by_executed_path) == {"claude/opus -> codex/gpt-5"}


def test_counts_and_project_separation_are_invariant_to_row_order():
    rows = [
        _row(event_id="c1", project=REPO_A, work_key="10", attempt_id="j1", status="complete", cost_usd=1.0, at=10),
        _row(
            event_id="p1",
            project=REPO_A,
            work_key="20",
            attempt_id=None,
            executed_route=None,
            status="assigned",
            at=11,
        ),
        _row(
            event_id="l1",
            project=REPO_A,
            work_key="30",
            attempt_id="j3",
            status="abandoned",
            cost_usd=0.4,
            at=12,
        ),
        _row(
            event_id="u1",
            project=REPO_A,
            work_key="40",
            attempt_id="j4",
            status="unknown",
            cost_usd=0.2,
            at=13,
        ),
        _row(
            event_id="b1",
            project=REPO_B,
            work_key="10",
            attempt_id="jb1",
            assigned_route="codex/gpt-5",
            executed_route="codex/gpt-5",
            status="complete",
            cost_usd=2.0,
            at=14,
        ),
        _row(
            event_id="ia",
            project=REPO_A,
            work_key="50",
            initiative_id="shared-init",
            attempt_id="ja50",
            status="incomplete",
            cost_usd=0.3,
            at=15,
        ),
        _row(
            event_id="ib",
            project=REPO_B,
            work_key="50",
            initiative_id="shared-init",
            attempt_id="jb50",
            status="lost",
            executed_route=None,
            executed=False,
            at=16,
        ),
    ]

    expected = eval_route_units.build(rows)
    assert expected.effective_units == 7
    assert expected.counts == UnitCounts(
        assigned=7,
        executed=5,
        complete=2,
        pending=2,
        lost=2,
        unknown=1,
    )
    assert expected.by_project[REPO_A].effective_units == 5
    assert expected.by_project[REPO_A].counts == UnitCounts(
        assigned=5, executed=4, complete=1, pending=2, lost=1, unknown=1
    )
    assert expected.by_project[REPO_B].effective_units == 2
    assert expected.by_project[REPO_B].counts == UnitCounts(
        assigned=2, executed=1, complete=1, pending=0, lost=1, unknown=0
    )

    rng = random.Random(5322)
    for _ in range(25):
        shuffled = list(rows)
        rng.shuffle(shuffled)
        assert eval_route_units.build(shuffled) == expected
    assert eval_route_units.build(list(reversed(rows))) == expected


def test_initiative_fixture_order_invariance_preserves_original_assignment_and_costs():
    rows = _initiative_fixture()
    expected = eval_route_units.build(rows)

    rng = random.Random(99)
    for _ in range(20):
        shuffled = list(rows)
        rng.shuffle(shuffled)
        assert eval_route_units.build(shuffled) == expected
    assert eval_route_units.build(list(reversed(rows))) == expected


def test_unresolved_parent_missing_identity_and_duplicates_do_not_inflate_sample_size():
    init_a = _row(
        event_id="a1",
        project=REPO_A,
        work_key="10",
        initiative_id="init-a",
        attempt_id="ja1",
        cost_usd=1.0,
        at=1,
    )
    init_b = _row(
        event_id="b1",
        project=REPO_A,
        work_key="20",
        initiative_id="init-b",
        attempt_id="jb1",
        cost_usd=1.5,
        at=2,
    )
    unresolved_repair = _row(
        event_id="u-repair",
        project=REPO_A,
        work_key="30",
        work_kind="repair",
        attempt_id="ju1",
        cost_usd=0.8,
        at=3,
    )
    unresolved_sentinel_parent = _row(
        event_id="u-parent",
        project=REPO_A,
        work_key="31",
        parent_id="unknown",
        attempt_id="ju2",
        cost_usd=0.6,
        at=4,
    )
    unresolved_flagged = _row(
        event_id="u-flag",
        project=REPO_A,
        work_key="32",
        parent_id="999",
        parent_unresolved=True,
        attempt_id="ju3",
        cost_usd=0.4,
        at=5,
    )
    missing_project = _row(
        event_id="m-proj",
        project=None,
        work_key="40",
        attempt_id="jm1",
        cost_usd=0.5,
        at=6,
    )
    missing_work_key = _row(
        event_id="m-key",
        project=REPO_A,
        work_key=None,
        attempt_id="jm2",
        cost_usd=0.5,
        at=7,
    )
    cycle_1 = _row(
        event_id="cyc1",
        project=REPO_A,
        work_key="51",
        parent_id="52",
        attempt_id="jc1",
        at=8,
    )
    cycle_2 = _row(
        event_id="cyc2",
        project=REPO_A,
        work_key="52",
        parent_id="51",
        attempt_id="jc2",
        at=9,
    )

    base = eval_route_units.build([init_a])
    assert base.effective_units == 1
    assert base.counts == UnitCounts(assigned=1, executed=1, complete=1, pending=0, lost=0, unknown=0)

    with_bad = eval_route_units.build(
        [
            init_a,
            unresolved_repair,
            unresolved_sentinel_parent,
            unresolved_flagged,
            missing_project,
            missing_work_key,
            cycle_1,
            cycle_2,
        ]
    )
    assert with_bad.effective_units == 1
    assert with_bad.counts == UnitCounts(assigned=1, executed=1, complete=1, pending=0, lost=0, unknown=7)
    assert with_bad.costs == base.costs
    assert {item.reason for item in with_bad.unresolved} == {
        "unresolved-parent",
        "missing-project",
        "missing-identity",
        "parent-cycle",
    }

    with_second_and_duplicates = eval_route_units.build(
        [
            init_a,
            dict(init_a),
            init_b,
            dict(init_b),
            unresolved_repair,
            dict(unresolved_repair),
            missing_project,
            dict(missing_project),
        ]
    )
    assert with_second_and_duplicates.effective_units == 2
    assert with_second_and_duplicates.counts == UnitCounts(
        assigned=2, executed=2, complete=2, pending=0, lost=0, unknown=2
    )
    assert with_second_and_duplicates.costs.cost_usd == 2.5
    assert with_second_and_duplicates.costs.distinct_attempts == 2
    assert with_second_and_duplicates.duplicate_events_ignored == 4


def test_parent_allocation_unit_groups_splits_and_repairs_without_initiative():
    rows = [
        _row(event_id="s1", work_key="101", parent_id="100", attempt_id="a1", cost_usd=1.0, at=1),
        _row(event_id="s2", work_key="102", parent_id="100", attempt_id="a2", cost_usd=1.5, at=2),
        _row(event_id="r1", work_key="201", repair_of="102", work_kind="repair", attempt_id="a3", cost_usd=0.5, at=3),
    ]
    report = eval_route_units.build(rows, allocation_unit="parent")

    assert report.effective_units == 1
    assert report.units[0].allocation_key == f"parent:{REPO_A}:100"
    assert report.units[0].costs.cost_usd == 3.0
    assert report.units[0].distinct_attempts == 3


def test_titles_never_merge_unrelated_work():
    rows = [
        _row(event_id="t1", work_key="10", attempt_id="a1", status="complete", cost_usd=1.0),
        _row(event_id="t2", work_key="11", attempt_id="a2", status="complete", cost_usd=1.0),
    ]
    rows[0]["title"] = "feat(eval): add units"
    rows[1]["title"] = "fix(eval): fix add units"

    report = eval_route_units.build(rows)
    assert report.effective_units == 2


def test_pending_repair_or_unsettled_split_keeps_unit_pending():
    rows = [
        _row(event_id="s1", work_key="101", parent_id="100", attempt_id="a1", status="complete", at=1),
        _row(
            event_id="r1",
            work_key="201",
            repair_of="101",
            work_kind="repair",
            attempt_id="a2",
            status="running",
            at=2,
        ),
    ]
    report = eval_route_units.build(rows)
    assert report.counts == UnitCounts(assigned=1, executed=1, complete=0, pending=1, lost=0, unknown=0)

    unsettled = eval_route_units.build(
        [_row(event_id="u1", work_key="301", parent_id="300", attempt_id="a3", status="complete", unsettled_split=True)]
    )
    assert unsettled.counts == UnitCounts(assigned=1, executed=1, complete=0, pending=1, lost=0, unknown=0)


def test_missing_telemetry_tracks_missing_counts_without_fabricating_zero_coverage():
    rows = [
        _row(event_id="e1", work_key="10", attempt_id="a1", cost_usd=1.25, tokens=None, active_seconds=30.0, at=1),
        _row(
            event_id="e2",
            work_key="11",
            parent_id="10",
            attempt_id="a2",
            cost_usd=None,
            tokens=1000,
            active_seconds=None,
            at=2,
        ),
    ]
    report = eval_route_units.build(rows)
    assert report.effective_units == 1
    costs = report.units[0].costs
    assert costs.cost_usd == 1.25
    assert costs.cost_usd_missing == 1
    assert costs.tokens == 1000
    assert costs.tokens_missing == 1
    assert costs.active_seconds == 30.0
    assert costs.active_seconds_missing == 1
    assert costs.cost_complete is False


def test_conflicting_event_replay_or_bad_inputs_raise():
    first = _row(event_id="dup", work_key="10", attempt_id="a1", status="complete", cost_usd=1.0)
    changed = {**first, "cost_usd": 2.0}
    with pytest.raises(EvalRouteUnitsError, match="dup"):
        eval_route_units.build([first, changed])

    with pytest.raises(EvalRouteUnitsError, match="status"):
        eval_route_units.build([_row(status="nonsense")])

    with pytest.raises(EvalRouteUnitsError, match="cost_usd"):
        eval_route_units.build([_row(cost_usd=-1.0)])

    with pytest.raises(EvalRouteUnitsError, match="allocation_unit"):
        eval_route_units.build([first], allocation_unit=cast(Any, "ticket"))

    with pytest.raises(EvalRouteUnitsError, match="work_kind"):
        eval_route_units.build([_row(work_kind="repiar")])


def test_immediate_fallback_preserves_original_assignment_over_later_repair():
    rows = [
        _row(
            event_id="p1",
            work_key="10",
            attempt_id="a1",
            at=10,
            assigned_route="claude/opus",
            executed_route="codex/gpt-5",
            fallback=True,
            status="complete",
            cost_usd=1.0,
        ),
        _row(
            event_id="r1",
            work_key="11",
            repair_of="10",
            work_kind="repair",
            attempt_id="a2",
            at=20,
            assigned_route="codex/gpt-5",
            executed_route="codex/gpt-5",
            fallback=False,
            status="complete",
            cost_usd=0.5,
        ),
    ]
    for perm in itertools.permutations(rows):
        report = eval_route_units.build(perm)
        assert report.effective_units == 1
        assert report.units[0].assigned_route == "claude/opus"
        assert report.units[0].executed_routes == ("codex/gpt-5",)
        assert report.units[0].fell_back is True


def test_untimed_retry_and_childless_split_parent_and_conflicting_repair_parent():
    untimed_retry = eval_route_units.build(
        [
            _row(event_id="u1", work_key="10", attempt_id="a1", attempt=1, status="failed"),
            _row(event_id="u2", work_key="10", attempt_id="a2", attempt=2, status="running"),
        ]
    )
    assert untimed_retry.counts == UnitCounts(assigned=1, executed=1, complete=0, pending=1, lost=0, unknown=0)

    childless_split = eval_route_units.build(
        [_row(event_id="sp1", work_key="100", work_kind="split-parent", attempt_id="a-plan", status="complete")]
    )
    assert childless_split.counts == UnitCounts(assigned=1, executed=1, complete=0, pending=1, lost=0, unknown=0)

    conflicting_repair = eval_route_units.build(
        [
            _row(event_id="s1", work_key="101", parent_id="100", attempt_id="a1", status="complete", cost_usd=1.0),
            _row(
                event_id="r-bad",
                work_key="201",
                repair_of="101",
                parent_id="999",
                work_kind="repair",
                attempt_id="a2",
                status="complete",
                cost_usd=0.5,
            ),
        ]
    )
    assert conflicting_repair.effective_units == 1
    assert conflicting_repair.counts == UnitCounts(assigned=1, executed=1, complete=1, pending=0, lost=0, unknown=1)
    assert conflicting_repair.unresolved[0].reason == "conflicting-parent"
    assert conflicting_repair.unresolved[0].work_key == "201"


def test_dataclass_input_serialization_and_render():
    rows = [
        RouteRow(
            event_id="d1",
            project=REPO_A,
            work_key="10",
            attempt_id="a1",
            assigned_route="claude/opus",
            executed_route="claude/opus",
            status="complete",
            cost_usd=1.5,
            tokens=3000,
            active_seconds=45.0,
            at=1.0,
        ),
        RouteRow(
            event_id="d2",
            project=REPO_B,
            work_key="10",
            attempt_id="a2",
            assigned_route="codex/gpt-5",
            executed_route=None,
            status="assigned",
            at=2.0,
        ),
    ]
    reports = [eval_route_units.build(perm) for perm in itertools.permutations(rows)]
    assert reports[0] == reports[1]
    payload = json.loads(json.dumps(reports[0].to_dict(), allow_nan=False))
    assert payload["effective_units"] == 2
    assert payload["counts"] == {
        "assigned": 2,
        "executed": 1,
        "complete": 1,
        "pending": 1,
        "lost": 0,
        "unknown": 0,
    }
    rendered = eval_route_units.render(reports[0])
    assert "assigned | executed | complete | pending | lost | unknown" in rendered
    assert REPO_A in rendered
    assert REPO_B in rendered
    assert "total" in rendered


def _route_row(work_key: int | str, **overrides: Any) -> RouteRow:
    return RouteRow(project="acme/app", work_key=work_key, **overrides)


def test_partial_timestamp_fallback_preserves_original_assignment_outcome_and_retry_count():
    rows = [
        _route_row(1, attempt=1, assigned_route="A", status="failed"),
        _route_row(1, attempt=2, at=20, assigned_route="B", executed_route="B", fallback=True, status="complete"),
    ]
    for perm in itertools.permutations(rows):
        report = eval_route_units.build(perm)
        assert report.effective_units == 1
        assert report.counts == UnitCounts(assigned=1, executed=1, complete=1, pending=0, lost=0, unknown=0)
        unit = report.units[0]
        assert unit.assigned_route == "A"
        assert unit.status == "complete"
        assert unit.retries == 1
        assert unit.fell_back is True
        assert unit.executed_routes == ("B",)

    with_initial_route = [
        _route_row(1, attempt=1, assigned_route="A", executed_route="A", status="failed"),
        _route_row(1, attempt=2, at=20, assigned_route="B", executed_route="B", fallback=True, status="complete"),
    ]
    for perm in itertools.permutations(with_initial_route):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"
        assert unit.executed_routes == ("A", "B")
        assert unit.status == "complete"
        assert unit.retries == 1

    same_attempt_partial = [
        _route_row(1, attempt=1, assigned_route="A", status="assigned"),
        _route_row(1, attempt=1, at=20, assigned_route="B", executed_route="B", fallback=True, status="complete"),
    ]
    for perm in itertools.permutations(same_attempt_partial):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"
        assert unit.status == "complete"

    timed_primary_untimed_retry = [
        _route_row(1, attempt=1, at=10, assigned_route="A", status="failed"),
        _route_row(1, attempt=2, assigned_route="B", executed_route="B", fallback=True, status="running"),
    ]
    for perm in itertools.permutations(timed_primary_untimed_retry):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"
        assert unit.status == "pending"
        assert unit.retries == 1

    multi_role_timed = [
        _route_row(1, role="plan", attempt=1, at=1, assigned_route="A", executed_route="A", status="failed"),
        _route_row(1, role="plan", attempt=2, at=5, assigned_route="A", executed_route="A", status="complete"),
        _route_row(1, role="build", attempt=1, at=10, assigned_route="A", executed_route="A", status="running"),
    ]
    for perm in itertools.permutations(multi_role_timed):
        unit = eval_route_units.build(perm).units[0]
        assert unit.status == "pending"
        assert unit.retries == 1


def test_explicit_and_implicit_retries_without_attempt_id_include_each_distinct_attempt_cost_once():
    rows = [
        _route_row(1, at=1, status="failed", cost_usd=1),
        _route_row(1, at=2, work_kind="retry", status="complete", cost_usd=2),
    ]
    for perm in itertools.permutations(rows):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    two_explicit_retries = [
        _route_row(1, at=1, status="failed", cost_usd=1),
        _route_row(1, at=2, work_kind="retry", status="failed", cost_usd=2),
        _route_row(1, at=3, work_kind="retry", status="complete", cost_usd=3),
    ]
    for perm in itertools.permutations(two_explicit_retries):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 3
        assert report.costs.cost_usd == 6.0
        assert report.units[0].retries == 2
        assert report.units[0].status == "complete"

    fallback_without_retry_kind = [
        _route_row(1, at=1, assigned_route="A", executed_route="A", status="failed", cost_usd=1),
        _route_row(1, at=2, assigned_route="B", executed_route="B", fallback=True, status="complete", cost_usd=2),
    ]
    for perm in itertools.permutations(fallback_without_retry_kind):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].assigned_route == "A"
        assert report.units[0].status == "complete"
        assert report.units[0].retries == 1

    single_attempt_lifecycle = [
        _route_row(1, at=1, status="running"),
        _route_row(1, at=2, status="complete", cost_usd=2),
    ]
    for perm in itertools.permutations(single_attempt_lifecycle):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 1
        assert report.costs.cost_usd == 2.0
        assert report.units[0].retries == 0



def _assert_one_fallback_retry(rows: list[RouteRow]) -> None:
    for perm in itertools.permutations(rows):
        report = eval_route_units.build(perm)
        assert report.effective_units == 1
        unit = report.units[0]
        assert unit.assigned_route == "A"
        assert unit.status == "complete"
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert unit.retries == 1


def test_fallback_after_identified_assignment_counts_the_failed_attempt():
    assignment = _route_row(1, at=0, assigned_route="A", status="assigned", attempt_id="a1")
    failed = _route_row(1, at=1, assigned_route="A", executed_route="A", status="failed", cost_usd=1)
    fallback = _route_row(1, at=2, assigned_route="B", executed_route="B", fallback=True, status="complete", cost_usd=2)

    _assert_one_fallback_retry([assignment, failed, fallback])
    _assert_one_fallback_retry([failed, fallback])
    _assert_one_fallback_retry([assignment, failed, replace(fallback, work_kind="retry")])
    _assert_one_fallback_retry([assignment, replace(failed, attempt_id="a1"), replace(fallback, attempt_id="b1")])
    _assert_one_fallback_retry([assignment, failed, fallback, fallback])
    _assert_one_fallback_retry(
        [assignment, replace(failed, event_id="e1"), replace(fallback, event_id="e2"), replace(fallback, event_id="e2")]
    )
    _assert_one_fallback_retry(
        [
            assignment,
            failed,
            _route_row(1, at=1.5, assigned_route="B", executed_route="B", fallback=True, status="running"),
            fallback,
        ]
    )

def test_non_executed_rows_with_zero_usage_or_explicit_false_do_not_count_as_executed():
    cancelled = eval_route_units.build([_route_row(1, status="cancelled", executed=False, cost_usd=0)])
    assert cancelled.counts == UnitCounts(assigned=0, executed=0, complete=0, pending=0, lost=1, unknown=0)
    assert cancelled.costs.distinct_attempts == 0

    zero_usage_cancelled = eval_route_units.build(
        [_route_row(1, status="cancelled", cost_usd=0, tokens=0, active_seconds=0, queue_seconds=10)]
    )
    assert zero_usage_cancelled.counts == UnitCounts(assigned=0, executed=0, complete=0, pending=0, lost=1, unknown=0)
    assert zero_usage_cancelled.costs.distinct_attempts == 0

    explicit_false_preflight = [
        _route_row(1, status="failed", executed=False, cost_usd=0),
        _route_row(2, status="timed_out", executed=False, queue_seconds=60),
        _route_row(3, status="cancelled", executed=False, executed_route="A", cost_usd=0),
    ]
    preflight = eval_route_units.build(explicit_false_preflight)
    assert preflight.counts == UnitCounts(assigned=0, executed=0, complete=0, pending=0, lost=3, unknown=0)
    assert preflight.costs.distinct_attempts == 0

    lifecycle_then_executed = [
        _route_row(1, at=1, status="assigned", assigned_route="A", executed=False, cost_usd=0),
        _route_row(1, at=2, status="complete", assigned_route="A", executed_route="A", cost_usd=1.5),
    ]
    for perm in itertools.permutations(lifecycle_then_executed):
        report = eval_route_units.build(perm)
        assert report.counts == UnitCounts(assigned=1, executed=1, complete=1, pending=0, lost=0, unknown=0)
        assert report.costs.distinct_attempts == 1
        assert report.costs.cost_usd == 1.5


def test_parent_allocation_rejects_unresolved_parents_even_with_initiative_id():
    siblings = [_route_row(k, work_kind="sibling", initiative_id="I", status="done") for k in range(5)]
    for perm in itertools.permutations(siblings):
        report = eval_route_units.build(perm, allocation_unit="parent")
        assert report.effective_units == 0
        assert len(report.unresolved) == 5
        assert {item.reason for item in report.unresolved} == {"unresolved-parent"}

    initiative_report = eval_route_units.build(siblings, allocation_unit="initiative")
    assert initiative_report.effective_units == 1
    assert initiative_report.unresolved == ()

    other_child_kinds = [
        _route_row(1, work_kind="split", initiative_id="I", status="done"),
        _route_row(2, work_kind="repair", initiative_id="I", status="done"),
        _route_row(3, work_kind="followup", initiative_id="I", status="done"),
        _route_row(4, work_kind="follow-up", initiative_id="I", status="done"),
    ]
    other_report = eval_route_units.build(other_child_kinds, allocation_unit="parent")
    assert other_report.effective_units == 0
    assert len(other_report.unresolved) == 4
    assert {item.reason for item in other_report.unresolved} == {"unresolved-parent"}

    chained_repair = [
        _route_row(10, work_kind="sibling", initiative_id="I", status="done"),
        _route_row(20, work_kind="repair", repair_of=10, status="done"),
    ]
    for perm in itertools.permutations(chained_repair):
        chained_report = eval_route_units.build(perm, allocation_unit="parent")
        assert chained_report.effective_units == 0
        assert len(chained_report.unresolved) == 2
        assert {item.reason for item in chained_report.unresolved} == {"unresolved-parent"}


def test_rejected_links_leave_independent_initiatives_separate():
    base_rows = [
        _route_row(10, parent_id=1, initiative_id="alpha", status="done"),
        _route_row(2, initiative_id="beta", status="done"),
    ]
    assert eval_route_units.build(base_rows).effective_units == 2

    conflicting_alpha = base_rows + [
        _route_row(20, work_kind="repair", repair_of=10, parent_id=2, initiative_id="alpha", status="done")
    ]
    for perm in itertools.permutations(conflicting_alpha):
        report = eval_route_units.build(perm)
        assert report.effective_units == 2
        assert report.counts == UnitCounts(assigned=0, executed=2, complete=2, pending=0, lost=0, unknown=1)
        assert [(u.reason, u.work_key) for u in report.unresolved] == [("conflicting-parent", "20")]

    conflicting_beta = base_rows + [
        _route_row(20, work_kind="repair", repair_of=10, parent_id=2, initiative_id="beta", status="done")
    ]
    for perm in itertools.permutations(conflicting_beta):
        report = eval_route_units.build(perm)
        assert report.effective_units == 2
        assert [(u.reason, u.work_key) for u in report.unresolved] == [("conflicting-parent", "20")]

    root_level_conflict = [
        _route_row(10, initiative_id="alpha", status="done"),
        _route_row(2, initiative_id="beta", status="done"),
        _route_row(20, work_kind="repair", repair_of=10, parent_id=2, initiative_id="alpha", status="done"),
    ]
    for perm in itertools.permutations(root_level_conflict):
        report = eval_route_units.build(perm)
        assert report.effective_units == 2
        assert [(u.reason, u.work_key) for u in report.unresolved] == [("conflicting-parent", "20")]

    self_cycle_repair = [
        _route_row(2, initiative_id="beta", status="done"),
        _route_row(20, work_kind="repair", repair_of=20, parent_id=2, initiative_id="alpha", status="done"),
    ]
    for perm in itertools.permutations(self_cycle_repair):
        report = eval_route_units.build(perm)
        assert report.effective_units == 1
        assert [(u.reason, u.work_key) for u in report.unresolved] == [("parent-cycle", "20")]

    conflicting_direct_parents = [
        _route_row(1, initiative_id="alpha", status="done"),
        _route_row(2, initiative_id="beta", status="done"),
        _route_row(20, work_kind="sibling", parent_id=1, initiative_id="alpha", status="done"),
        _route_row(20, work_kind="sibling", parent_id=2, initiative_id="alpha", status="done"),
    ]
    for perm in itertools.permutations(conflicting_direct_parents):
        report = eval_route_units.build(perm)
        assert report.effective_units == 2
        assert [(u.reason, u.work_key) for u in report.unresolved] == [("conflicting-parent", "20")]

    chained_on_rejected_repair = conflicting_alpha + [
        _route_row(21, work_kind="repair", repair_of=20, initiative_id="alpha", status="done")
    ]
    for perm in itertools.permutations(chained_on_rejected_repair):
        report = eval_route_units.build(perm)
        assert report.effective_units == 2
        assert [(u.reason, u.work_key) for u in report.unresolved] == [
            ("conflicting-parent", "20"),
            ("conflicting-parent", "21"),
        ]


def test_same_attempt_untimed_fallback_omitting_parent_preserves_original_assignment():
    same_attempt = [
        _route_row(
            1,
            work_kind="sibling",
            initiative_id="I",
            parent_id=9,
            attempt_id="x",
            at=1,
            assigned_route="A",
            status="assigned",
        ),
        _route_row(
            1,
            work_kind="sibling",
            initiative_id="I",
            attempt_id="x",
            assigned_route="B",
            executed_route="B",
            fallback=True,
            status="complete",
        ),
    ]
    for perm in itertools.permutations(same_attempt):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"
        assert unit.executed_routes == ("B",)
        assert unit.fell_back is True
        assert unit.status == "complete"
        assert unit.distinct_attempts == 1
        assert unit.retries == 0

    both_untimed = [
        _route_row(
            1,
            work_kind="sibling",
            initiative_id="I",
            parent_id=9,
            attempt_id="x",
            assigned_route="A",
            status="assigned",
        ),
        _route_row(
            1,
            work_kind="sibling",
            initiative_id="I",
            attempt_id="x",
            assigned_route="B",
            executed_route="B",
            fallback=True,
            status="complete",
        ),
    ]
    for perm in itertools.permutations(both_untimed):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"
        assert unit.executed_routes == ("B",)
        assert unit.status == "complete"

    anonymous_same_work = [
        _route_row(1, work_kind="sibling", initiative_id="I", parent_id=9, at=1, assigned_route="A", status="assigned"),
        _route_row(1, work_kind="sibling", initiative_id="I", assigned_route="B", executed_route="B", fallback=True, status="complete"),
    ]
    for perm in itertools.permutations(anonymous_same_work):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"
        assert unit.executed_routes == ("B",)
        assert unit.status == "complete"

    pre_attempt_assignment = [
        _route_row(1, work_kind="sibling", initiative_id="I", parent_id=9, at=1, assigned_route="A", status="assigned"),
        _route_row(
            1,
            work_kind="sibling",
            initiative_id="I",
            attempt_id="x",
            assigned_route="B",
            executed_route="B",
            fallback=True,
            status="complete",
        ),
    ]
    for perm in itertools.permutations(pre_attempt_assignment):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"
        assert unit.executed_routes == ("B",)
        assert unit.status == "complete"

    fallback_adds_split_parent_kind = [
        _route_row(1, work_kind="primary", initiative_id="I", attempt_id="x", at=1, assigned_route="A", status="assigned"),
        _route_row(
            1,
            work_kind="split-parent",
            initiative_id="I",
            attempt_id="x",
            assigned_route="B",
            executed_route="B",
            fallback=True,
            status="complete",
        ),
    ]
    for perm in itertools.permutations(fallback_adds_split_parent_kind):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"
        assert unit.executed_routes == ("B",)

    sibling_with_missing_parent_fallback = [
        _route_row(1, parent_id=9, initiative_id="I", at=1, assigned_route="A", status="assigned"),
        _route_row(2, initiative_id="I", assigned_route="B", executed_route="B", fallback=True, status="complete"),
    ]
    for perm in itertools.permutations(sibling_with_missing_parent_fallback):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"

    present_parent_beats_child_when_untimed = [
        _route_row(9, initiative_id="I", assigned_route="A", status="complete"),
        _route_row(1, work_kind="sibling", initiative_id="I", parent_id=9, assigned_route="B", status="assigned"),
    ]
    for perm in itertools.permutations(present_parent_beats_child_when_untimed):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"


def test_numbered_and_unnumbered_retry_lifecycle_updates_count_cost_once():
    numbered_retry_merge = [
        _route_row(1, attempt=1, at=1, status="failed", cost_usd=1),
        _route_row(1, attempt=2, work_kind="retry", at=2, status="complete", cost_usd=2),
        _route_row(1, attempt=2, work_kind="retry", at=3, status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(numbered_retry_merge):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    numbered_retry_merge_without_kind = [
        _route_row(1, attempt=1, at=1, status="failed", cost_usd=1),
        _route_row(1, attempt=2, work_kind="retry", at=2, status="complete", cost_usd=2),
        _route_row(1, attempt=2, at=3, status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(numbered_retry_merge_without_kind):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    numbered_retry_failed_then_abandoned = [
        _route_row(1, attempt=1, at=1, status="failed", cost_usd=1),
        _route_row(1, attempt=2, work_kind="retry", at=2, status="failed", cost_usd=2),
        _route_row(1, attempt=2, work_kind="retry", at=3, status="abandoned", cost_usd=2),
    ]
    for perm in itertools.permutations(numbered_retry_failed_then_abandoned):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].retries == 1
        assert report.units[0].status == "lost"

    numbered_retry_omitting_attempt_id_on_merge = [
        _route_row(1, attempt=1, attempt_id="a1", at=1, status="failed", cost_usd=1),
        _route_row(1, attempt=2, attempt_id="a2", work_kind="retry", at=2, status="complete", cost_usd=2),
        _route_row(1, attempt=2, work_kind="retry", at=3, status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(numbered_retry_omitting_attempt_id_on_merge):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    unnumbered_retry_merge = [
        _route_row(1, at=1, status="failed", cost_usd=1),
        _route_row(1, work_kind="retry", at=2, status="complete", cost_usd=2),
        _route_row(1, work_kind="retry", at=3, status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(unnumbered_retry_merge):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    unnumbered_fallback_retry_merge_omitting_fallback = [
        _route_row(1, at=1, assigned_route="A", executed_route="A", status="failed", cost_usd=1),
        _route_row(1, work_kind="retry", at=2, assigned_route="B", executed_route="B", fallback=True, status="complete", cost_usd=2),
        _route_row(1, work_kind="retry", at=3, assigned_route="B", executed_route="B", status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(unnumbered_fallback_retry_merge_omitting_fallback):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].assigned_route == "A"
        assert report.units[0].executed_routes == ("A", "B")
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    primary_and_retry_lifecycle_updates = [
        _route_row(1, attempt=1, at=1, status="failed", cost_usd=1),
        _route_row(1, attempt=1, at=2, status="abandoned", cost_usd=1),
        _route_row(1, attempt=2, work_kind="retry", at=3, status="complete", cost_usd=2),
        _route_row(1, attempt=2, work_kind="retry", at=4, status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(primary_and_retry_lifecycle_updates):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"


def test_repair_or_hierarchy_reference_on_fallback_sibling_preserves_original_assignment():
    def sibling(k: int, **kw: Any) -> RouteRow:
        return _route_row(k, work_kind="sibling", parent_id=9, initiative_id="I", status="complete", **kw)

    repair_on_fallback_sibling = [
        sibling(1, at=1, assigned_route="A", executed_route="A"),
        sibling(2, assigned_route="B", executed_route="B", fallback=True),
        _route_row(3, work_kind="repair", repair_of=2, at=3, status="done"),
    ]
    for perm in itertools.permutations(repair_on_fallback_sibling):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"
        assert unit.executed_routes == ("A", "B")
        assert unit.fell_back is True
        assert unit.status == "complete"
        assert unit.repairs == 1

    repair_on_untimed_sibling = [
        sibling(1, at=1, assigned_route="A", executed_route="A"),
        sibling(2, assigned_route="B", executed_route="B"),
        _route_row(3, work_kind="repair", repair_of=2, at=3, status="done"),
    ]
    for perm in itertools.permutations(repair_on_untimed_sibling):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"

    split_child_on_fallback_sibling = [
        sibling(1, at=1, assigned_route="A", executed_route="A"),
        sibling(2, assigned_route="B", executed_route="B", fallback=True),
        _route_row(3, work_kind="split", parent_id=2, at=3, status="done"),
    ]
    for perm in itertools.permutations(split_child_on_fallback_sibling):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"
        assert unit.fell_back is True

    fallback_split_parent_vs_non_fallback = [
        _route_row(1, work_kind="primary", initiative_id="I", at=1, assigned_route="A", status="assigned"),
        _route_row(
            2,
            work_kind="split-parent",
            initiative_id="I",
            assigned_route="B",
            executed_route="B",
            fallback=True,
            status="complete",
        ),
    ]
    for perm in itertools.permutations(fallback_split_parent_vs_non_fallback):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"

    unassigned_parent_with_non_fallback_child_and_fallback_root = [
        _route_row(9, initiative_id="I", status="complete"),
        _route_row(1, work_kind="sibling", parent_id=9, initiative_id="I", at=1, assigned_route="A", status="complete"),
        _route_row(2, initiative_id="I", assigned_route="B", executed_route="B", fallback=True, status="complete"),
    ]
    for perm in itertools.permutations(unassigned_parent_with_non_fallback_child_and_fallback_root):
        unit = eval_route_units.build(perm).units[0]
        assert unit.assigned_route == "A"

    repair_and_untimed_merge_on_fallback_sibling = [
        sibling(1, at=1, assigned_route="A", executed_route="A", cost_usd=1),
        sibling(2, assigned_route="B", executed_route="B", fallback=True, cost_usd=2),
        _route_row(2, work_kind="sibling", parent_id=9, initiative_id="I", assigned_route="B", executed_route="B", status="merged", cost_usd=2),
        _route_row(3, work_kind="repair", repair_of=2, at=3, status="done", cost_usd=0.5),
    ]
    for perm in itertools.permutations(repair_and_untimed_merge_on_fallback_sibling):
        report = eval_route_units.build(perm)
        unit = report.units[0]
        assert unit.assigned_route == "A"
        assert report.costs.distinct_attempts == 3
        assert report.costs.cost_usd == 3.5
        assert unit.retries == 0
        assert unit.repairs == 1


def test_untimed_lifecycle_update_omitting_fallback_counts_attempt_cost_once():
    untimed_merge = [
        _route_row(1, at=1, assigned_route="A", executed_route="A", status="failed", cost_usd=1),
        _route_row(1, work_kind="retry", at=2, assigned_route="B", executed_route="B", fallback=True, status="complete", cost_usd=2),
        _route_row(1, work_kind="retry", assigned_route="B", executed_route="B", status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(untimed_merge):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].assigned_route == "A"
        assert report.units[0].executed_routes == ("A", "B")
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    untimed_merge_omitting_route = [
        _route_row(1, at=1, assigned_route="A", executed_route="A", status="failed", cost_usd=1),
        _route_row(1, work_kind="retry", at=2, assigned_route="B", executed_route="B", fallback=True, status="complete", cost_usd=2),
        _route_row(1, work_kind="retry", status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(untimed_merge_omitting_route):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].assigned_route == "A"
        assert report.units[0].executed_routes == ("A", "B")
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    both_untimed = [
        _route_row(1, at=1, assigned_route="A", executed_route="A", status="failed", cost_usd=1),
        _route_row(1, work_kind="retry", assigned_route="B", executed_route="B", fallback=True, status="complete", cost_usd=2),
        _route_row(1, work_kind="retry", assigned_route="B", executed_route="B", status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(both_untimed):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    same_timestamp_merge = [
        _route_row(1, at=1, assigned_route="A", executed_route="A", status="failed", cost_usd=1),
        _route_row(1, work_kind="retry", at=2, assigned_route="B", executed_route="B", fallback=True, status="complete", cost_usd=2),
        _route_row(1, work_kind="retry", at=2, assigned_route="B", executed_route="B", status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(same_timestamp_merge):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    implicit_fallback_untimed_merge = [
        _route_row(1, at=1, assigned_route="A", executed_route="A", status="failed", cost_usd=1),
        _route_row(1, at=2, assigned_route="B", executed_route="B", fallback=True, status="complete", cost_usd=2),
        _route_row(1, assigned_route="B", executed_route="B", status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(implicit_fallback_untimed_merge):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].assigned_route == "A"
        assert report.units[0].executed_routes == ("A", "B")
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    untimed_abandoned_omitting_fallback = [
        _route_row(1, at=1, assigned_route="A", executed_route="A", status="failed", cost_usd=1),
        _route_row(1, work_kind="retry", at=2, assigned_route="B", executed_route="B", fallback=True, status="failed", cost_usd=2),
        _route_row(1, work_kind="retry", assigned_route="B", executed_route="B", status="abandoned", cost_usd=2),
    ]
    for perm in itertools.permutations(untimed_abandoned_omitting_fallback):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].retries == 1
        assert report.units[0].status == "lost"

    fallback_running_then_untimed_complete_omitting_fallback = [
        _route_row(1, at=1, assigned_route="A", executed_route="A", status="failed", cost_usd=1),
        _route_row(1, work_kind="retry", at=2, assigned_route="B", executed_route="B", fallback=True, status="running"),
        _route_row(1, work_kind="retry", assigned_route="B", executed_route="B", status="complete", cost_usd=2),
    ]
    for perm in itertools.permutations(fallback_running_then_untimed_complete_omitting_fallback):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    failed_primary_then_untimed_running_fallback = [
        _route_row(1, at=1, assigned_route="A", executed_route="A", status="failed", cost_usd=1),
        _route_row(1, assigned_route="B", executed_route="B", fallback=True, status="running"),
    ]
    for perm in itertools.permutations(failed_primary_then_untimed_running_fallback):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.units[0].assigned_route == "A"
        assert report.units[0].status == "pending"

    attempt_id_then_untimed_merge_omitting_id_and_fallback = [
        _route_row(1, attempt_id="a1", at=2, assigned_route="A", executed_route="B", fallback=True, status="complete", cost_usd=2),
        _route_row(1, assigned_route="A", executed_route="B", status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(attempt_id_then_untimed_merge_omitting_id_and_fallback):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 1
        assert report.costs.cost_usd == 2.0
        assert report.units[0].assigned_route == "A"
        assert report.units[0].status == "complete"

    two_attempt_ids_then_untimed_merge_omitting_id = [
        _route_row(1, attempt_id="a1", at=1, assigned_route="A", executed_route="A", status="failed", cost_usd=1),
        _route_row(1, attempt_id="a2", at=2, assigned_route="B", executed_route="B", fallback=True, status="complete", cost_usd=2),
        _route_row(1, assigned_route="B", executed_route="B", status="merged", cost_usd=2),
    ]
    for perm in itertools.permutations(two_attempt_ids_then_untimed_merge_omitting_id):
        report = eval_route_units.build(perm)
        assert report.costs.distinct_attempts == 2
        assert report.costs.cost_usd == 3.0
        assert report.units[0].assigned_route == "A"
        assert report.units[0].executed_routes == ("A", "B")
        assert report.units[0].retries == 1
        assert report.units[0].status == "complete"

    fallback_sibling_attempt_id_merge_omitting_id_and_fallback = [
        _route_row(1, work_kind="sibling", parent_id=9, initiative_id="I", at=1, assigned_route="A", executed_route="A", status="merged", cost_usd=1),
        _route_row(2, work_kind="sibling", parent_id=9, initiative_id="I", attempt_id="a2", assigned_route="B", executed_route="B", fallback=True, status="complete", cost_usd=2),
        _route_row(2, work_kind="sibling", parent_id=9, initiative_id="I", assigned_route="B", executed_route="B", status="done", cost_usd=2),
        _route_row(3, work_kind="split", parent_id=2, at=3, status="done", cost_usd=0.5),
    ]
    for perm in itertools.permutations(fallback_sibling_attempt_id_merge_omitting_id_and_fallback):
        report = eval_route_units.build(perm)
        assert report.units[0].assigned_route == "A"
        assert report.costs.distinct_attempts == 3
        assert report.costs.cost_usd == 3.5
