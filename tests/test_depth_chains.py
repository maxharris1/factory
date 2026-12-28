from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.plan import CYCLE_DEPTH
from tests.test_dispatcher import handled_outcome
from tests.test_followup_depth import BACKLOG, DepthActions, Flow, follows, park_with_done_wake, record_fed_pr, splits
from tests.test_followup_findings import (
    FOLLOWUP_A,
    FOLLOWUP_B,
    FOLLOWUP_C,
    LATER_ID,
    VERDICT_ID,
    at_round,
    verdict_ticket,
)
from tests.test_hooks import FakeBot
from tests.test_split_depth import ISSUE, REPO, DepthFlow, assert_held, assert_split

ORIGINAL = 10
SOURCE = 350
Bodies = dict[int, tuple[str, str]]
Lineage = tuple[tuple[int, int], ...]


def record_parked(flow: DepthFlow, issue: int, source: int | None, depths: tuple[int, int] | None = None) -> None:
    with flow.queue.connect() as connection:
        connection.execute(
            "INSERT INTO followup_filings (repo, ticket_id, comment_id, round, title, body, labels, status, "
            "issue_number, created_at, source_issue, followup_depth, split_depth) "
            "VALUES (?, ?, 'old', 4, 't', 'b', '[]', 'commented', ?, 1, ?, ?, ?)",
            (REPO, f"9{issue}", issue, source, *(depths or (None, None))),
        )


@pytest.mark.parametrize(
    ("lineage", "bodies", "parked", "depth"),
    [
        pytest.param(((20, ORIGINAL),), {ISSUE: follows(20)}, {}, 1, id="split-then-follow-up"),
        pytest.param(((ISSUE, 20),), {20: follows(ORIGINAL)}, {}, 1, id="follow-up-then-split"),
        pytest.param(((ISSUE, 30), (20, ORIGINAL)), {30: follows(20)}, {}, 2, id="split-follow-up-split"),
        pytest.param(((ISSUE, 30), (20, ORIGINAL)), {}, {30: 20}, 2, id="split-parked-split"),
        pytest.param((), {ISSUE: splits(30), 30: follows(20), 20: splits(ORIGINAL)}, {}, 2, id="legacy-lineage"),
        pytest.param(((20, ORIGINAL),), {ISSUE: follows(30)}, {30: 20}, 1, id="promoted-from-parked"),
        pytest.param(
            ((ISSUE, 50), (40, 30), (20, ORIGINAL)), {50: follows(40), 30: follows(20)}, {}, 3, id="alternating-twice"
        ),
        pytest.param((), {ISSUE: follows(20), 20: follows(ORIGINAL)}, {}, 0, id="follow-ups-alone"),
        pytest.param(((20, ORIGINAL),), {ISSUE: follows(20, "stranger")}, {}, 0, id="untrusted-follow-up"),
    ],
)
def test_split_depth_counts_every_split_and_no_follow_up(
    tmp_path: Path, lineage: Lineage, bodies: Bodies, parked: dict[int, int], depth: int
) -> None:
    for limit in (depth, depth + 1):
        path = tmp_path / str(limit)
        path.mkdir()
        flow = DepthFlow(path, limit, lineage=lineage, issues=bodies)
        for issue, source in parked.items():
            record_parked(flow, issue, source)

        outcome = flow.split()

        if limit == depth:
            assert outcome == "waiting-max-size"
            assert_held(flow, f"split.max_depth is {limit}")
        else:
            assert outcome == "auto-split"
            assert_split(flow)


def both(first: tuple[str, str], second: tuple[str, str]) -> tuple[str, str]:
    return first[0], f"{first[1]}\n{second[1]}"


@pytest.mark.parametrize(
    ("bodies", "depths"),
    [
        pytest.param({ISSUE: both(splits(20), follows(ORIGINAL)), 20: follows(ORIGINAL)}, (1, 1), id="part-kept-follow-up"),
        pytest.param({ISSUE: both(follows(20), splits(ORIGINAL)), 20: splits(ORIGINAL)}, (1, 1), id="follow-up-kept-split"),
        pytest.param({ISSUE: both(follows(ORIGINAL), splits(20)), 20: follows(ORIGINAL)}, (1, 1), id="other-line-order"),
        pytest.param(
            {
                ISSUE: both(splits(30), follows(20)), 30: both(splits(25), follows(20)),
                25: follows(20), 20: splits(ORIGINAL),
            },
            (1, 3), id="nested-parts-kept-follow-up",
        ),
    ],
)
def test_a_body_that_names_both_parents_counts_each_edge(
    tmp_path: Path, bodies: Bodies, depths: tuple[int, int]
) -> None:
    followup_depth, split_depth = depths
    for limit in (split_depth, split_depth + 1):
        path = tmp_path / str(limit)
        path.mkdir()
        flow = DepthFlow(path, limit, issues=bodies)

        flow.split()

        if limit == split_depth:
            assert_held(flow, f"split.max_depth is {limit}")
        else:
            assert_split(flow)
    path = tmp_path / "follow-up"
    path.mkdir()
    assert Flow(path, bodies={**bodies, SOURCE: bodies[ISSUE]}).file() == (followup_depth, split_depth)


def test_a_chain_whose_bodies_all_name_two_parents_reads_each_issue_once_per_check(tmp_path: Path) -> None:
    chain = range(ISSUE, ISSUE - 40, -1)
    flow = DepthFlow(tmp_path, 100, issues={number: both(splits(number - 1), follows(number - 2)) for number in chain})

    assert flow.split() == "auto-split"

    assert_split(flow)
    recorded, before_filing = flow.actions.reads[:42], flow.actions.reads[42:]
    assert sorted(recorded) == sorted(before_filing) == list(range(ISSUE - 41, ISSUE + 1))


def test_an_unset_split_limit_ignores_a_mixed_chain_and_reads_no_issue(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, None, lineage=((ISSUE, 30), (20, ORIGINAL)), issues={30: follows(20)})

    assert flow.split() == "auto-split"

    assert_split(flow)
    assert flow.actions.reads == []


def test_split_depth_adds_the_depths_a_filing_stored(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 3, lineage=((ISSUE, 30),))
    record_parked(flow, 30, 20, (0, 2))

    assert flow.split() == "waiting-max-size"

    assert_held(flow, "already at split depth 3")


def test_split_depth_follows_a_legacy_filing_through_the_feeders_pr_row(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 1, lineage=((20, ORIGINAL),), issues={ISSUE: follows(30)})
    record_parked(flow, 30, None)
    record_fed_pr(flow, 20, "930")

    assert flow.split() == "waiting-max-size"

    assert_held(flow, "split.max_depth is 1")


@pytest.mark.parametrize(
    ("lineage", "bodies", "parked"),
    [
        pytest.param(((20, ISSUE),), {ISSUE: follows(20)}, {}, id="follow-up-of-its-own-part"),
        pytest.param(((ISSUE, 20),), {}, {20: ISSUE}, id="part-of-its-own-parked-follow-up"),
        pytest.param((), {ISSUE: splits(20), 20: follows(ISSUE)}, {}, id="legacy-lineage"),
        pytest.param(((ISSUE, 40), (30, 20)), {20: follows(30), 40: follows(30)}, {}, id="above-the-ticket"),
    ],
)
@pytest.mark.parametrize("limit", [50, CYCLE_DEPTH + 1])
def test_a_mixed_cycle_files_no_part(
    tmp_path: Path, limit: int, lineage: Lineage, bodies: Bodies, parked: dict[int, int]
) -> None:
    flow = DepthFlow(tmp_path, limit, lineage=lineage, issues=bodies)
    for issue, source in parked.items():
        record_parked(flow, issue, source)

    assert flow.split() == "waiting-max-size"

    assert_held(flow, "cycle")


def test_a_retried_split_on_a_capped_mixed_chain_comments_once_and_files_nothing(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, None, lineage=((20, ORIGINAL),), issues={ISSUE: follows(20)}, fail_at=1)
    assert flow.split() == "auto-split"
    flow.limit(1)
    flow.actions.crash_after_post = True
    with pytest.raises(SystemExit):
        flow.poll()
    flow.actions.crash_after_post = False

    flow.poll()
    flow.poll()

    assert_held(flow, "split.max_depth is 1")


def mixed_followup_flow(tmp_path: Path, limit: int | None) -> Flow:
    bodies = {30: follows(20), 20: splits(15), 15: follows(ORIGINAL)}
    return Flow(tmp_path, limit=limit, bodies=bodies, lineage={SOURCE: 30})


@pytest.mark.parametrize(("limit", "backlog"), [(0, True), (1, True), (2, True), (3, False), (None, False)])
def test_follow_up_depth_counts_every_follow_up_and_no_split(
    tmp_path: Path, limit: int | None, backlog: bool
) -> None:
    flow = mixed_followup_flow(tmp_path, limit)

    detail = park_with_done_wake(flow, flow.ticket())

    [(_title, _body, labels)] = flow.actions.issues.values()
    assert labels == ((BACKLOG,) if backlog else ())
    assert ("followup_issue" in detail) is not backlog
    assert flow.depths() == ((None, None) if limit is None else (2, 2))


def test_a_retried_follow_up_on_a_mixed_chain_files_one_backlog_issue(tmp_path: Path) -> None:
    flow = mixed_followup_flow(tmp_path, 2)
    ticket = flow.ticket()
    flow.record(ticket)
    flow.actions.crash_after_create = True
    with pytest.raises(SystemExit):
        flow.dispatcher.followups.park(ticket)
    flow.actions.crash_after_create = False

    flow.dispatcher.followups.park(ticket)
    flow.dispatcher.followups.park(ticket)

    assert flow.actions.creates == 1
    [(_title, _body, labels)] = flow.actions.issues.values()
    assert labels == (BACKLOG,)
    assert flow.row()["status"] == "commented"


def file_follow_up(flow: DepthFlow, source: int) -> None:
    ticket = verdict_ticket("REVISE", 4, (FOLLOWUP_A,))
    ticket = replace(
        ticket, ticket_id="43", pr_number="43", source_issue=f"#{source}",
        factory=replace(ticket.factory, followup_max_depth=1),
    )
    with flow.queue.connect() as connection:
        flow.dispatcher.followups.record(connection, ticket, ticket.comments[0], 4)
    flow.dispatcher.followups.park(ticket)


def test_both_limits_hold_a_part_of_a_promoted_follow_up(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 1, lineage=((ISSUE, 20),), issues={20: follows(ORIGINAL)})
    assert flow.split() == "waiting-max-size"
    assert_held(flow, "split.max_depth is 1")

    file_follow_up(flow, ISSUE)

    [(_title, _body, labels)] = flow.actions.issues.values()
    assert labels == (BACKLOG,)


def test_a_follow_up_filed_from_a_part_keeps_the_split_count_once_promoted(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 1, lineage=((20, ORIGINAL),))
    file_follow_up(flow, 20)
    [filed] = flow.actions.issues
    flow.actions.issues.clear()
    flow.actions.source[ISSUE] = follows(filed)

    assert flow.split() == "waiting-max-size"

    assert_held(flow, "already at split depth 1")


def file_from(flow: DepthFlow, pr: str, source: int, limit: int = 1) -> None:
    ticket = verdict_ticket("REVISE", 4, (FOLLOWUP_A,), verdict_id=f"verdict-{pr}")
    ticket = replace(
        ticket, ticket_id=pr, pr_number=pr, source_issue=f"#{source}",
        factory=replace(ticket.factory, followup_max_depth=limit),
    )
    with flow.queue.connect() as connection:
        flow.dispatcher.followups.record(connection, ticket, ticket.comments[0], 4)
    flow.dispatcher.followups.park(ticket)


@pytest.mark.parametrize("planned", ["promoted", "backlog-issue"])
@pytest.mark.parametrize("shared", [False, True], ids=["alone", "shared"])
def test_another_prs_finding_on_a_backlog_issue_keeps_its_split_depth(
    tmp_path: Path, shared: bool, planned: str
) -> None:
    flow = DepthFlow(
        tmp_path, 1, lineage=((60, 50),), issues={50: follows(ORIGINAL), 80: follows(70), 70: follows(ORIGINAL)}
    )
    flow.actions.open_issue_labels = lambda _ticket, _number: (BACKLOG,)
    file_from(flow, "61", 60)
    if shared:
        file_from(flow, "81", 80)
    [filed] = flow.actions.issues
    with flow.queue.connect() as connection:
        stored = connection.execute(
            "SELECT issue_number, followup_depth, split_depth FROM followup_filings ORDER BY ticket_id"
        ).fetchall()
        assert [tuple(row) for row in stored] == [(filed, 1, 1), (filed, 2, 0)][: 1 + shared]
        if planned == "backlog-issue":
            connection.execute("UPDATE followup_filings SET issue_number = ?", (ISSUE,))
    flow.actions.issues.clear()
    if planned == "promoted":
        flow.actions.source[ISSUE] = follows(filed)

    assert flow.split() == "waiting-max-size"

    assert_held(flow, "already at split depth 1")


def test_a_shared_filing_counts_a_source_whose_depths_were_never_stored(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 1, lineage=((60, ORIGINAL),), issues={ISSUE: follows(30), 80: follows(ORIGINAL)})
    record_parked(flow, 30, 60)
    record_parked(flow, 31, 80, (1, 0))
    with flow.queue.connect() as connection:
        connection.execute("UPDATE followup_filings SET issue_number = 30")

    assert flow.split() == "waiting-max-size"

    assert_held(flow, "split.max_depth is 1")


def fail_reads_of(flow: DepthFlow, *missing: int) -> None:
    read = flow.actions.read_followup_issue

    def read_or_fail(repo: str, number: int):
        if number in missing:
            raise RuntimeError("404")
        return read(repo, number)

    flow.actions.read_followup_issue = read_or_fail


@pytest.mark.parametrize(
    ("limit", "lineage", "bodies", "stored"),
    [
        pytest.param(1, ((ISSUE, ORIGINAL),), {}, {}, id="recorded-split"),
        pytest.param(2, ((ISSUE, 20), (20, ORIGINAL)), {}, {}, id="nested-recorded-splits"),
        pytest.param(1, (), {ISSUE: splits(ORIGINAL)}, {}, id="legacy-split"),
        pytest.param(1, ((20, ORIGINAL),), {ISSUE: follows(20)}, {}, id="split-above-a-follow-up"),
        pytest.param(2, ((ISSUE, 30),), {}, {30: (0, 1)}, id="stored-depths"),
        pytest.param(
            2, ((30, 20), (20, 15)), {ISSUE: both(splits(ORIGINAL), follows(30))}, {}, id="other-parent-is-gone"
        ),
        pytest.param(50, ((30, ISSUE),), {ISSUE: both(splits(ORIGINAL), follows(30))}, {}, id="cycle-past-a-gone-parent"),
    ],
)
def test_a_proven_cap_holds_the_plan_though_an_ancestor_cannot_be_read(
    tmp_path: Path, limit: int, lineage: Lineage, bodies: Bodies, stored: dict[int, tuple[int, int]]
) -> None:
    flow = DepthFlow(tmp_path, limit, lineage=lineage, issues=bodies)
    for issue, depths in stored.items():
        record_parked(flow, issue, 15, depths)
    fail_reads_of(flow, ORIGINAL, 15)

    assert flow.split() == "waiting-max-size"
    flow.poll()

    assert_held(flow, "cycle" if limit == 50 else f"split.max_depth is {limit}")


def test_a_recorded_split_that_proves_the_cap_reads_no_issue(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 1, lineage=((ISSUE, ORIGINAL),))

    assert flow.split() == "waiting-max-size"

    assert flow.actions.reads == []


def test_an_unread_ancestor_below_the_cap_still_files_nothing(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 2, lineage=((ISSUE, ORIGINAL),))
    fail_reads_of(flow, ORIGINAL)

    with pytest.raises(RuntimeError, match="404"):
        flow.split()

    assert flow.actions.issues == {}
    assert flow.state()["workflow_state"] == "plan-check"


def test_a_blocking_finding_on_a_capped_mixed_chain_still_queues_the_fix(tmp_path: Path) -> None:
    actions = DepthActions({SOURCE: splits(20), 20: follows(ORIGINAL)})
    dispatcher, queue = at_round(tmp_path, actions, 4)
    ticket = verdict_ticket("REVISE", 4, ("1. [blocking] lib/d.py:4 lets any caller read the row.", FOLLOWUP_B))

    dispatcher.process(
        replace(
            ticket, source_issue=f"#{SOURCE}",
            factory=replace(ticket.factory, followup_max_depth=1, split_max_depth=1),
        )
    )

    assert handled_outcome(queue, VERDICT_ID) == "queued-review-fix"
    fix = queue.claim("claude")
    assert fix is not None and fix.request.action == "fix"
    [(_title, body, labels)] = actions.issues.values()
    assert labels == (BACKLOG,)
    assert "[blocking]" not in body


def cycle_through_a_stored_parent(tmp_path: Path, bodies: Bodies) -> DepthFlow:
    """PR 381's finding joins the backlog issue its own source, #380, was split from."""
    flow = DepthFlow(tmp_path, 4, issues={60: follows(ORIGINAL), 380: splits(300), **bodies})
    flow.actions.open_issue_labels = lambda _ticket, _number: (BACKLOG,)
    file_from(flow, "61", 60)
    file_from(flow, "381", 380)
    assert list(flow.actions.issues) == [300]
    flow.actions.issues.clear()
    return flow


REACHED_TWICE = [
    pytest.param({ISSUE: both(follows(380), splits(300))}, id="backlog-issue-first"),
    pytest.param({ISSUE: both(follows(300), splits(380))}, id="its-part-first"),
    pytest.param({ISSUE: both(follows(370), splits(300)), 370: follows(380)}, id="through-a-longer-path"),
]


@pytest.mark.parametrize("bodies", REACHED_TWICE)
def test_a_cycle_through_a_stored_parent_files_no_part(tmp_path: Path, bodies: Bodies) -> None:
    flow = cycle_through_a_stored_parent(tmp_path, bodies)

    assert flow.split() == "waiting-max-size"
    flow.poll()

    assert_held(flow, "cycle")


@pytest.mark.parametrize("bodies", REACHED_TWICE)
def test_a_cycle_through_a_stored_parent_leaves_no_promotable_follow_up(tmp_path: Path, bodies: Bodies) -> None:
    flow = cycle_through_a_stored_parent(tmp_path, bodies)
    flow.actions.open_issue_labels = lambda _ticket, _number: None

    file_from(flow, "500", ISSUE, limit=5)

    [(_title, _body, labels)] = flow.actions.issues.values()
    assert labels == (BACKLOG,)


def test_a_cycle_through_two_stored_parents_files_no_part(tmp_path: Path) -> None:
    flow = DepthFlow(
        tmp_path, 9,
        issues={
            ISSUE: both(splits(70), follows(80)), 70: both(splits(30), follows(40)),
            80: both(splits(50), follows(60)), 50: splits(40), 60: splits(30),
        },
    )
    record_parked(flow, 30, 50, (0, 1))
    record_parked(flow, 40, 60, (0, 1))

    assert flow.split() == "waiting-max-size"

    assert_held(flow, "cycle")


@pytest.mark.parametrize("limit", [2, 3])
def test_a_stored_parent_reached_twice_without_a_cycle_keeps_its_count(tmp_path: Path, limit: int) -> None:
    flow = DepthFlow(tmp_path, limit, issues={ISSUE: both(follows(380), splits(300)), 380: splits(ORIGINAL)})
    record_parked(flow, 300, 380, (0, 1))

    flow.split()

    if limit == 2:
        assert_held(flow, "already at split depth 2")
    else:
        assert_split(flow)


LONG = range(ISSUE, ISSUE - 600, -1)


def long_chain(tmp_path: Path, limit: int, last: int) -> DepthFlow:
    parents = {number: number - 1 for number in LONG} | {LONG[-1]: last}
    return DepthFlow(
        tmp_path, limit, lineage=tuple((number, parents[number]) for number in LONG[::2]),
        issues={number: follows(parents[number]) for number in LONG[1::2]},
    )


def test_a_long_cycle_holds_the_plan_once(tmp_path: Path) -> None:
    flow = long_chain(tmp_path, 301, last=ISSUE)

    assert flow.split() == "waiting-max-size"
    flow.poll()

    assert_held(flow, "cycle")


@pytest.mark.parametrize("limit", [300, 301])
def test_a_long_mixed_chain_counts_every_split(tmp_path: Path, limit: int) -> None:
    flow = long_chain(tmp_path, limit, last=ORIGINAL)

    flow.split()

    if limit == 300:
        assert_held(flow, "already at split depth 300")
    else:
        assert_split(flow)


def test_a_long_split_chain_files_its_follow_up_once(tmp_path: Path) -> None:
    flow = Flow(tmp_path, limit=1, lineage={number: number + 1 for number in range(SOURCE, SOURCE + 600)})

    assert flow.file() == (0, 600)

    flow.dispatcher.followups.park(flow.ticket())
    assert flow.actions.creates == 1


def test_a_cycle_files_a_backlog_issue_though_another_parent_cannot_be_read(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 1, issues={ISSUE: both(splits(ORIGINAL), follows(30)), 30: splits(ISSUE)})
    fail_reads_of(flow, ORIGINAL)

    file_from(flow, "500", ISSUE, limit=5)

    [(_title, _body, labels)] = flow.actions.issues.values()
    assert labels == (BACKLOG,)


def recorded_cycle_above_a_stored_parent(tmp_path: Path, limit: int, lineage: Lineage) -> DepthFlow:
    flow = DepthFlow(tmp_path, limit, lineage=lineage, issues={60: follows(ORIGINAL)})
    flow.actions.open_issue_labels = lambda _ticket, _number: (BACKLOG,)
    file_from(flow, "61", 60)
    file_from(flow, "381", 380)
    assert list(flow.actions.issues) == [300]
    flow.actions.issues.clear()
    return flow


RECORDED_CYCLES = [
    pytest.param(((380, 300), (ISSUE, 300)), id="one-split"),
    pytest.param(((380, 370), (370, 300), (ISSUE, 300)), id="two-splits"),
    pytest.param(((380, 300), (ISSUE, 1000), (1000, 300)), id="further-below"),
]


@pytest.mark.parametrize("lineage", RECORDED_CYCLES)
@pytest.mark.parametrize("missing", [(), (300, 380)], ids=["readable", "unreadable"])
def test_a_recorded_cycle_above_a_stored_parent_files_no_part(
    tmp_path: Path, lineage: Lineage, missing: tuple[int, ...]
) -> None:
    flow = recorded_cycle_above_a_stored_parent(tmp_path, 9, lineage)
    fail_reads_of(flow, *missing)
    flow.actions.reads.clear()

    assert flow.split() == "waiting-max-size"
    flow.poll()

    assert_held(flow, "cycle")
    assert flow.actions.reads == []


@pytest.mark.parametrize("lineage", RECORDED_CYCLES)
def test_a_recorded_cycle_above_a_stored_parent_leaves_no_promotable_follow_up(
    tmp_path: Path, lineage: Lineage
) -> None:
    flow = recorded_cycle_above_a_stored_parent(tmp_path, 9, lineage)
    flow.actions.open_issue_labels = lambda _ticket, _number: None

    file_from(flow, "500", ISSUE, limit=9)

    [(_title, _body, labels)] = flow.actions.issues.values()
    assert labels == (BACKLOG,)


@pytest.mark.parametrize(
    ("lineage", "backlog"), [(((380, 300),), True), (((380, 370),), False)], ids=["cycle", "no-cycle"]
)
def test_a_raised_limit_does_not_promote_a_later_finding_from_a_recorded_cycle(
    tmp_path: Path, lineage: Lineage, backlog: bool
) -> None:
    flow = DepthFlow(tmp_path, 1, lineage=lineage, issues={60: follows(ORIGINAL), 370: follows(ORIGINAL)})
    flow.actions.open_issue_labels = lambda _ticket, _number: (BACKLOG,)
    file_from(flow, "61", 60)
    file_from(flow, "381", 380)
    assert list(flow.actions.issues) == [300]
    flow.actions.issues.clear()
    flow.actions.open_issue_labels = lambda _ticket, _number: None
    later = verdict_ticket("REVISE", 5, (FOLLOWUP_C,), verdict_id=LATER_ID)
    later = replace(
        later, ticket_id="381", pr_number="381", source_issue="#380",
        factory=replace(later.factory, followup_max_depth=9),
    )
    with flow.queue.connect() as connection:
        flow.dispatcher.followups.record(connection, later, later.comments[0], 5)
    flow.dispatcher.followups.hold_done_wake(later, later.comments[0], {"outcome": "merged"})

    flow.dispatcher.followups.park(later)

    [(_title, _body, labels)] = flow.actions.issues.values()
    assert labels == ((BACKLOG,) if backlog else ())
    [wake] = [job for job in FakeBot(flow.queue, "grok").drain() if job.request.action == "done"]
    assert ("followup_issue" in wake.request.detail) is not backlog


def test_a_recorded_cycle_through_two_stored_filings_files_no_part(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 9, lineage=((ISSUE, 30),))
    record_parked(flow, 30, 40, (1, 0))
    record_parked(flow, 40, 30, (1, 0))

    assert flow.split() == "waiting-max-size"

    assert_held(flow, "cycle")


@pytest.mark.parametrize("limit", [3, 4])
def test_recorded_edges_above_a_stored_parent_do_not_change_its_count(tmp_path: Path, limit: int) -> None:
    flow = DepthFlow(tmp_path, limit, lineage=((ISSUE, 30), (20, 15), (15, ORIGINAL), (ORIGINAL, 5), (5, 4)))
    record_parked(flow, 30, 20, (0, 2))

    flow.split()

    assert flow.actions.reads == []
    if limit == 3:
        assert_held(flow, "already at split depth 3")
    else:
        assert_split(flow)


def pending_cycle_above_a_stored_parent(tmp_path: Path, limit: int, *, delivered: bool) -> DepthFlow:
    """PR 381's finding chose backlog issue #300, which its source #380 was split from."""
    flow = DepthFlow(tmp_path, limit, lineage=((380, 300), (ISSUE, 300)), issues={60: follows(ORIGINAL)})
    flow.actions.open_issue_labels = lambda _ticket, _number: (BACKLOG,)
    file_from(flow, "61", 60)
    if delivered:
        flow.actions.crash_after_addition = True
        with pytest.raises(SystemExit):
            file_from(flow, "381", 380)
        flow.actions.crash_after_addition = False
    else:
        flow.actions.fail_before_addition = True
        file_from(flow, "381", 380)
    assert list(flow.actions.issues) == [300]
    flow.actions.issues.clear()
    return flow


@pytest.mark.parametrize("delivered", [False, True])
def test_a_pending_backlog_comment_holds_a_plan_only_if_it_was_delivered(tmp_path: Path, delivered: bool) -> None:
    flow = pending_cycle_above_a_stored_parent(tmp_path, 9, delivered=delivered)

    outcome = flow.split()

    if delivered:
        assert outcome == "waiting-max-size"
        assert_held(flow, "cycle")
    else:
        assert outcome == "auto-split"
        assert_split(flow)


@pytest.mark.parametrize("limit", [1, 9])
def test_an_unread_backlog_comment_delays_the_plan_unless_the_cap_is_proven(tmp_path: Path, limit: int) -> None:
    flow = pending_cycle_above_a_stored_parent(tmp_path, limit, delivered=True)
    has_marker = flow.actions.issue_has_marker

    def fail(*_args) -> bool:
        raise RuntimeError("comments are down")

    flow.actions.issue_has_marker = fail
    if limit == 1:
        assert flow.split() == "waiting-max-size"
        assert_held(flow, "split.max_depth is 1")
        return
    with pytest.raises(RuntimeError, match="comments are down"):
        flow.split()
    assert flow.actions.issues == {}

    flow.actions.issue_has_marker = has_marker
    flow.poll()

    assert_held(flow, "cycle")
