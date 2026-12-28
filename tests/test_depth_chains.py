from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.plan import CYCLE_DEPTH
from tests.test_dispatcher import handled_outcome
from tests.test_followup_depth import BACKLOG, DepthActions, Flow, follows, park_with_done_wake, record_fed_pr, splits
from tests.test_followup_findings import FOLLOWUP_A, FOLLOWUP_B, VERDICT_ID, at_round, verdict_ticket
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
