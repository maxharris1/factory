from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import intake_pause
from lib.dispatch.followups import Followups
from lib.dispatch.plan import CYCLE_DEPTH
from lib.dispatch.schema import ensure_followup_filings
from lib.dispatch.types import TrackedTicket
from lib.dispatcher import Dispatcher
from lib.feeder import ensure_tables
from lib.feeder_gates import Progress, RefStatus, github_ref
from lib.followups import followup_issue, followup_marker, followup_parent
from lib.orch_yml import Intake, Project
from tests.test_dispatcher import FakeGrokDelivery, handled_outcome, setup
from tests.test_feeder import (
    FACTORY_MD,
    GITHUB_ORCH,
    FakeGitHub,
    issue as intake_issue,
    make_feeder,
    rows as feeder_rows,
)
from tests.test_followup_findings import (
    FOLLOWUP_A,
    FOLLOWUP_B,
    FOLLOWUP_C,
    LATER_ID,
    VERDICT_ID,
    FollowupActions,
    at_round,
    verdict_ticket,
)
from tests.test_hooks import FakeBot
from tests.test_natural_intake import GITHUB_NATURAL_ORCH

REPO = "owner/repo"
TRUSTED = "grok-login"
ORIGINAL = 10
SOURCE = 350
REALISTIC_CAP = 50


def follows(parent: int, author: str = TRUSTED) -> tuple[str, str]:
    return author, f"Follow-up of #{parent}\n\n## Goal\nFix it.\n"


def splits(parent: int, author: str = TRUSTED) -> tuple[str, str]:
    return author, f"Split from #{parent}\n\n## Goal\nBuild it.\n"


def parked_on(parent: int, author: str = TRUSTED) -> tuple[str, str]:
    return author, f"## Goal\nFix it. This is f-1 from the #156 round 1 review, parked on #{parent}.\n"


class DepthActions(FollowupActions):
    def __init__(self, bodies: dict[int, tuple[str, str]]) -> None:
        super().__init__()
        self.bodies = bodies
        self.reads: list[int] = []
        self.read_error: Exception | None = None
        self.assignees: tuple[str, ...] = ()

    def read_followup_issue(self, repo: str, number: int) -> SimpleNamespace:
        assert repo == REPO
        if self.read_error is not None:
            error, self.read_error = self.read_error, None
            raise error
        self.reads.append(number)
        author, body = self.bodies.get(number, (TRUSTED, "An original ticket.\n"))
        return SimpleNamespace(author=author, title="", body=body, assignees=self.assignees)


class Flow:
    def __init__(
        self,
        tmp_path: Path,
        *,
        limit: int | None = 1,
        bodies: dict[int, tuple[str, str]] | None = None,
        parked: dict[int, int | None] | None = None,
        lineage: dict[int, int] | None = None,
    ) -> None:
        self.actions = DepthActions(bodies or {})
        self.dispatcher, self.queue = setup(tmp_path, review_actions=self.actions)
        self.limit = limit
        with self.queue.connect() as connection:
            connection.execute(
                "CREATE TABLE split_lineage (repo TEXT NOT NULL, child_issue INTEGER NOT NULL, "
                "parent_issue INTEGER NOT NULL, parent_pr INTEGER NOT NULL, PRIMARY KEY (repo, child_issue))"
            )
            connection.executemany(
                "INSERT INTO split_lineage VALUES (?, ?, ?, 9000)",
                [(REPO, child, parent) for child, parent in (lineage or {}).items()],
            )
            connection.executemany(
                "INSERT INTO followup_filings (repo, ticket_id, comment_id, round, title, body, labels, "
                "status, issue_number, created_at, source_issue) "
                "VALUES (?, ?, 'old', 4, 't', 'b', '[]', 'commented', ?, 1, ?)",
                [(REPO, f"9{issue}", issue, source) for issue, source in (parked or {}).items()],
            )

    def ticket(self, source: str | None = f"#{SOURCE}", *, later: bool = False) -> TrackedTicket:
        ticket = (
            verdict_ticket("REVISE", 5, (FOLLOWUP_C,), verdict_id=LATER_ID)
            if later
            else verdict_ticket("REVISE", 4, (FOLLOWUP_A,))
        )
        return replace(
            ticket, source_issue=source, factory=replace(ticket.factory, followup_max_depth=self.limit)
        )

    def record(self, ticket: TrackedTicket, round_number: int = 4) -> None:
        with self.queue.connect() as connection:
            self.dispatcher.followups.record(connection, ticket, ticket.comments[0], round_number)

    def file(self) -> tuple[int | None, int | None]:
        self.record(self.ticket())
        self.dispatcher.followups.park(self.ticket())
        assert self.actions.creates == 1
        return self.depths()

    def row(self, comment_id: str = VERDICT_ID) -> sqlite3.Row:
        with self.queue.connect() as connection:
            return connection.execute(
                "SELECT source_issue, followup_depth, split_depth, status FROM followup_filings WHERE comment_id = ?",
                (comment_id,),
            ).fetchone()

    def depths(self, comment_id: str = VERDICT_ID) -> tuple[int | None, int | None]:
        row = self.row(comment_id)
        return row["followup_depth"], row["split_depth"]


@pytest.mark.parametrize(("source", "stored"), [("#350", 350), (None, 42)])
def test_record_stores_the_source_issue_and_leaves_the_depths_open(
    tmp_path: Path, source: str | None, stored: int
) -> None:
    flow = Flow(tmp_path)

    flow.record(flow.ticket(source))

    assert tuple(flow.row()) == (stored, None, None, "pending")
    assert flow.actions.reads == []


@pytest.mark.parametrize("limit", [0, 1])
def test_a_set_limit_stores_an_original_source_at_depth_zero(tmp_path: Path, limit: int) -> None:
    flow = Flow(tmp_path, limit=limit)

    assert flow.file() == (0, 0)


def test_an_unset_limit_stores_no_depth_and_reads_no_issue(tmp_path: Path) -> None:
    flow = Flow(tmp_path, limit=None, bodies={SOURCE: follows(ORIGINAL)}, parked={SOURCE: ORIGINAL})

    assert flow.file() == (None, None)
    assert flow.row()["source_issue"] == SOURCE
    assert flow.actions.reads == []


@pytest.mark.parametrize("limit", [0, 1])
@pytest.mark.parametrize(
    ("bodies", "parked", "lineage", "depths"),
    [
        pytest.param({}, {SOURCE: ORIGINAL}, {}, (1, 0), id="parked"),
        pytest.param({}, {SOURCE: None}, {}, (1, 0), id="parked-before-the-source-column"),
        pytest.param({SOURCE: follows(ORIGINAL)}, {}, {}, (1, 0), id="follow-up-of-original"),
        pytest.param({SOURCE: follows(300)}, {300: ORIGINAL}, {}, (1, 0), id="promoted-from-parked"),
        pytest.param({SOURCE: follows(300)}, {300: None}, {}, (1, 0), id="promoted-from-legacy-parked"),
        pytest.param({SOURCE: follows(ORIGINAL)}, {SOURCE: ORIGINAL}, {}, (1, 0), id="parked-row-beats-body"),
        pytest.param({SOURCE: follows(ORIGINAL, "Grok-Login")}, {}, {}, (1, 0), id="login-case"),
        pytest.param({SOURCE: follows(ORIGINAL, "stranger")}, {}, {}, (0, 0), id="untrusted-follow-up"),
        pytest.param({SOURCE: splits(ORIGINAL, "stranger")}, {}, {}, (0, 0), id="untrusted-split"),
        pytest.param({}, {SOURCE: 300, 300: ORIGINAL}, {}, (2, 0), id="parked-twice"),
        pytest.param({SOURCE: follows(20), 20: follows(ORIGINAL)}, {}, {}, (2, 0), id="follow-up-twice"),
        pytest.param({340: follows(300)}, {SOURCE: 340, 300: ORIGINAL}, {}, (2, 0), id="second-generation"),
        pytest.param({}, {}, {SOURCE: 20, 20: ORIGINAL}, (0, 2), id="split-lineage"),
        pytest.param({SOURCE: splits(ORIGINAL)}, {}, {}, (0, 1), id="split-from"),
        pytest.param({20: splits(ORIGINAL)}, {SOURCE: 30}, {30: 20}, (1, 2), id="mixed"),
        pytest.param({SOURCE: parked_on(300)}, {300: ORIGINAL}, {}, (1, 0), id="promoted-in-prose"),
        pytest.param({SOURCE: parked_on(300)}, {}, {}, (0, 0), id="prose-naming-an-ordinary-issue"),
        pytest.param({SOURCE: parked_on(300, "stranger")}, {300: ORIGINAL}, {}, (0, 0), id="untrusted-prose"),
        pytest.param(
            {SOURCE: (TRUSTED, splits(20)[1] + parked_on(300)[1]), 20: parked_on(300)}, {300: ORIGINAL}, {}, (1, 1),
            id="split-that-copied-its-parents-prose",
        ),
    ],
)
def test_the_source_issue_depths_count_each_generation(
    tmp_path: Path,
    limit: int,
    bodies: dict[int, tuple[str, str]],
    parked: dict[int, int | None],
    lineage: dict[int, int],
    depths: tuple[int, int],
) -> None:
    flow = Flow(tmp_path, limit=limit, bodies=bodies, parked=parked, lineage=lineage)

    assert flow.file() == depths


def test_a_project_intake_trusted_author_counts(tmp_path: Path) -> None:
    flow = Flow(tmp_path, bodies={SOURCE: follows(ORIGINAL, "Operator")})
    flow.dispatcher.wake_routes[REPO] = Project(
        REPO, intake=Intake(label="factory:ready", trusted=frozenset({"operator"}))
    )

    assert flow.file() == (1, 0)


def test_the_depths_are_stored_before_filing_and_survive_an_edited_source(tmp_path: Path) -> None:
    flow = Flow(tmp_path, bodies={SOURCE: follows(ORIGINAL)})
    ticket = flow.ticket()
    flow.record(ticket)
    flow.actions.crash_after_create = True
    with pytest.raises(SystemExit):
        flow.dispatcher.followups.park(ticket)
    assert tuple(flow.row()) == (SOURCE, 1, 0, "pending")
    reads = list(flow.actions.reads)

    flow.actions.crash_after_create = False
    flow.actions.bodies = {SOURCE: follows(20), 20: splits(ORIGINAL)}
    flow.dispatcher.followups.park(ticket)

    assert tuple(flow.row()) == (SOURCE, 1, 0, "commented")
    assert flow.actions.reads == reads
    assert flow.actions.creates == 1


def test_a_later_round_reuses_the_stored_depths(tmp_path: Path) -> None:
    flow = Flow(tmp_path, bodies={SOURCE: follows(ORIGINAL)})
    assert flow.file() == (1, 0)
    reads = list(flow.actions.reads)

    flow.actions.bodies = {}
    later = flow.ticket(later=True)
    flow.record(later, 5)
    flow.dispatcher.followups.park(later)

    assert tuple(flow.row(LATER_ID)) == (SOURCE, 1, 0, "commented")
    assert flow.actions.reads == reads


def test_a_pending_row_from_before_the_source_column_gets_its_source_and_depths(tmp_path: Path) -> None:
    flow = Flow(tmp_path, parked={SOURCE: ORIGINAL})
    flow.record(flow.ticket())
    with flow.queue.connect() as connection:
        connection.execute("UPDATE followup_filings SET source_issue = NULL WHERE comment_id = ?", (VERDICT_ID,))

    flow.dispatcher.followups.park(flow.ticket())

    assert tuple(flow.row()) == (SOURCE, 1, 0, "commented")


def test_a_failed_ancestor_read_holds_the_filing_and_the_done_wake_until_it_succeeds(tmp_path: Path) -> None:
    flow = Flow(tmp_path, bodies={SOURCE: follows(ORIGINAL)})
    ticket = flow.ticket()
    flow.record(ticket)
    flow.dispatcher.followups.hold_done_wake(ticket, ticket.comments[0], {"outcome": "merged"})
    flow.actions.read_error = RuntimeError("transient issue API failure")
    bot = FakeBot(flow.queue, "grok")

    flow.dispatcher.followups.park(ticket)
    assert tuple(flow.row()) == (SOURCE, None, None, "pending")
    assert flow.actions.creates == 0
    assert bot.drain() == []

    flow.dispatcher.followups.park(ticket)
    assert tuple(flow.row()) == (SOURCE, 1, 0, "commented")
    assert flow.actions.creates == 1
    assert [job.request.action for job in bot.drain()] == ["done"]


def test_an_unset_limit_files_and_wakes_when_issue_reads_fail(tmp_path: Path) -> None:
    flow = Flow(tmp_path, limit=None)
    ticket = flow.ticket()
    flow.record(ticket)
    flow.dispatcher.followups.hold_done_wake(ticket, ticket.comments[0], {"outcome": "merged"})
    flow.actions.read_error = RuntimeError("issue API is down")

    flow.dispatcher.followups.park(ticket)

    assert tuple(flow.row()) == (SOURCE, None, None, "commented")
    assert flow.actions.creates == 1
    assert [job.request.action for job in FakeBot(flow.queue, "grok").drain()] == ["done"]


@pytest.mark.parametrize(
    ("bodies", "parked", "lineage"),
    [
        pytest.param({SOURCE: follows(SOURCE)}, {}, {}, id="self"),
        pytest.param({SOURCE: follows(20), 20: follows(SOURCE)}, {}, {}, id="follow-up-of"),
        pytest.param({}, {SOURCE: 20, 20: SOURCE}, {}, id="parked"),
        pytest.param({20: follows(SOURCE)}, {SOURCE: 20}, {}, id="parked-and-follow-up-of"),
        pytest.param({}, {SOURCE: 20}, {20: SOURCE}, id="parked-and-split"),
        pytest.param({SOURCE: follows(20), 20: splits(SOURCE)}, {}, {}, id="follow-up-of-and-split-from"),
    ],
)
def test_a_cycle_ends_the_walk_over_any_realistic_limit(
    tmp_path: Path, bodies: dict[int, tuple[str, str]], parked: dict[int, int | None], lineage: dict[int, int]
) -> None:
    flow = Flow(tmp_path, bodies=bodies, parked=parked, lineage=lineage)

    assert flow.file() == (CYCLE_DEPTH, CYCLE_DEPTH)
    assert CYCLE_DEPTH > REALISTIC_CAP


def test_a_stored_cycle_carries_to_the_next_generation(tmp_path: Path) -> None:
    flow = Flow(tmp_path, parked={SOURCE: ORIGINAL})
    with flow.queue.connect() as connection:
        connection.execute("UPDATE followup_filings SET followup_depth = ?, split_depth = ?", (CYCLE_DEPTH, CYCLE_DEPTH))

    assert flow.file() == (CYCLE_DEPTH, CYCLE_DEPTH)


def test_a_stored_depth_carries_to_the_next_generation_after_its_source_is_edited(tmp_path: Path) -> None:
    flow = Flow(tmp_path, parked={SOURCE: 20})
    with flow.queue.connect() as connection:
        connection.execute("UPDATE followup_filings SET followup_depth = 1, split_depth = 2")

    assert flow.file() == (2, 2)
    assert flow.actions.reads == []


def test_a_stored_depth_of_the_prs_own_number_yields_to_the_feeders_pr_row(tmp_path: Path) -> None:
    flow = Flow(tmp_path, parked={SOURCE: int(f"9{SOURCE}")}, bodies={20: follows(ORIGINAL)})
    with flow.queue.connect() as connection:
        connection.execute("UPDATE followup_filings SET followup_depth = 0, split_depth = 0")
    record_fed_pr(flow, 20, f"9{SOURCE}")

    assert flow.file() == (2, 0)


def test_an_older_table_gains_the_columns_and_keeps_its_rows() -> None:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE followup_filings (repo TEXT NOT NULL, ticket_id TEXT NOT NULL, comment_id TEXT NOT NULL, "
        "round INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, labels TEXT NOT NULL, "
        "status TEXT NOT NULL CHECK (status IN ('pending', 'filed', 'commented')), issue_number INTEGER, "
        "created_at REAL NOT NULL, PRIMARY KEY (repo, ticket_id, comment_id))"
    )
    connection.execute("INSERT INTO followup_filings VALUES ('r', '1', 'c', 4, 't', 'b', '[]', 'filed', 300, 1)")
    connection.commit()

    for _ in range(2):
        ensure_followup_filings(connection)

    assert connection.execute(
        "SELECT issue_number, status, source_issue, followup_depth, split_depth FROM followup_filings"
    ).fetchall() == [(300, "filed", None, None, None)]


@pytest.mark.parametrize(
    ("body", "parent"),
    [
        ("Context.\n\nFollow-up of #135 (review).\n", 135),
        ("```\nFollow-up of #135\n```\n", None),
        ("Example:\n\n    Follow-up of #135\n", None),
        ("> Follow-up of #135\n", None),
        ("This is a Follow-up of #135\n", None),
        ("Follow-up of #0\n", None),
        ("Split from #135\n", None),
        ("", None),
    ],
)
def test_followup_parent_reads_only_an_unfenced_line_start(body: str, parent: int | None) -> None:
    assert followup_parent(body) == parent


BACKLOG = "hardening-backlog"
BACKLOG_ISSUE = 340


def park_with_done_wake(flow: Flow, ticket: TrackedTicket) -> dict[str, object]:
    flow.record(ticket)
    flow.dispatcher.followups.hold_done_wake(ticket, ticket.comments[0], {"outcome": "merged"})
    flow.dispatcher.followups.park(ticket)
    [wake] = [job for job in FakeBot(flow.queue, "grok").drain() if job.request.action == "done"]
    detail = json.loads(str(wake.request.detail))
    del detail["link"]
    return detail


def other_ticket(flow: Flow) -> TrackedTicket:
    return replace(flow.ticket(later=True), ticket_id="43", pr_number="43")


def seed_backlog_issue(flow: Flow, labels: tuple[str, ...] = (BACKLOG,), number: int = BACKLOG_ISSUE) -> None:
    flow.actions.issues[number] = ("Follow-ups from #41 r4", "", labels)
    with flow.queue.connect() as connection:
        connection.execute(
            "INSERT INTO followup_filings (repo, ticket_id, comment_id, round, title, body, labels, status, "
            "issue_number, created_at, source_issue, followup_depth, split_depth) "
            "VALUES (?, '41', ?, 4, 't', 'b', ?, 'commented', ?, 2, 20, 1, 0)",
            (REPO, f"seed-{number}", json.dumps([BACKLOG]), number),
        )


ORIGINAL_SOURCE: dict[str, dict] = {}
FOLLOWUP_SOURCE = {"bodies": {SOURCE: follows(ORIGINAL)}}
PARKED_SOURCE = {"parked": {SOURCE: ORIGINAL}}
SECOND_GENERATION = {"bodies": {SOURCE: follows(20), 20: follows(ORIGINAL)}}
CYCLE = {"bodies": {SOURCE: follows(20), 20: follows(SOURCE)}}


@pytest.mark.parametrize(
    ("limit", "ancestry", "backlog"),
    [
        pytest.param(0, ORIGINAL_SOURCE, True, id="0-original"),
        pytest.param(0, FOLLOWUP_SOURCE, True, id="0-follow-up"),
        pytest.param(1, ORIGINAL_SOURCE, False, id="1-original"),
        pytest.param(1, FOLLOWUP_SOURCE, True, id="1-follow-up"),
        pytest.param(1, PARKED_SOURCE, True, id="1-parked"),
        pytest.param(1, {"bodies": {SOURCE: follows(ORIGINAL, "stranger")}}, False, id="1-untrusted-follow-up"),
        pytest.param(1, {"bodies": {SOURCE: splits(ORIGINAL)}}, False, id="1-split"),
        pytest.param(2, FOLLOWUP_SOURCE, False, id="2-follow-up"),
        pytest.param(2, SECOND_GENERATION, True, id="2-second-generation"),
        pytest.param(REALISTIC_CAP, CYCLE, True, id="cycle"),
        pytest.param(CYCLE_DEPTH + 1, CYCLE, True, id="cycle-under-a-limit-past-the-sentinel"),
        pytest.param(2**63, CYCLE, True, id="cycle-under-a-limit-past-sqlite-integers"),
        pytest.param(2**63, SECOND_GENERATION, False, id="huge-limit-second-generation"),
        pytest.param(None, ORIGINAL_SOURCE, False, id="unset-original"),
        pytest.param(None, PARKED_SOURCE, False, id="unset-parked"),
        pytest.param(None, CYCLE, False, id="unset-cycle"),
    ],
)
def test_only_an_over_limit_follow_up_goes_to_the_backlog_and_out_of_the_done_wake(
    tmp_path: Path, limit: int | None, ancestry: dict[str, dict], backlog: bool
) -> None:
    flow = Flow(tmp_path, limit=limit, **ancestry)

    detail = park_with_done_wake(flow, flow.ticket())

    [(number, (_title, _body, labels))] = flow.actions.issues.items()
    assert labels == ((BACKLOG,) if backlog else ())
    assert detail == ({"outcome": "merged"} if backlog else {"outcome": "merged", "followup_issue": number})


def test_the_backlog_uses_the_configured_label_and_the_stale_sweep_sees_it(tmp_path: Path) -> None:
    flow = Flow(tmp_path, **FOLLOWUP_SOURCE)
    ticket = flow.ticket()
    ticket = replace(ticket, factory=replace(ticket.factory, follow_up_backlog_label="Later"))
    flow.record(ticket)

    flow.dispatcher.followups.park(ticket)

    [(number, (_title, _body, labels))] = flow.actions.issues.items()
    assert labels == ("Later",)
    settled, _deferred = flow.dispatcher.followups.settled_groups()
    assert [group.labels for group in settled if group.issue_number == number] == [("Later",)]


@pytest.mark.parametrize("labels", [(BACKLOG,), ("Hardening-Backlog", "bug")])
def test_an_over_limit_follow_up_joins_another_tickets_open_backlog_issue(
    tmp_path: Path, labels: tuple[str, ...]
) -> None:
    flow = Flow(tmp_path, **FOLLOWUP_SOURCE)
    seed_backlog_issue(flow, labels)

    detail = park_with_done_wake(flow, flow.ticket())

    assert flow.actions.creates == 0
    assert len(flow.actions.issue_comments[BACKLOG_ISSUE]) == 1
    assert detail == {"outcome": "merged"}


@pytest.mark.parametrize("left", ["closed", "released", "intake-label", "taken"])
def test_an_over_limit_follow_up_leaves_an_unusable_backlog_issue_alone(tmp_path: Path, left: str) -> None:
    flow = Flow(tmp_path, **FOLLOWUP_SOURCE)
    seed_backlog_issue(
        flow, {"released": (), "intake-label": (BACKLOG, "factory:ready")}.get(left, (BACKLOG,)), number=250
    )
    if left == "closed":
        flow.actions.closed.add(250)
    if left == "taken":
        flow.actions.assignees = ("bob",)
        flow.dispatcher.wake_routes[REPO] = Project(
            REPO, shared_repo=True, intake=Intake(github_assignees=frozenset({"alice"}))
        )
    first = flow.ticket()
    flow.record(first)
    flow.dispatcher.followups.park(first)

    assert flow.actions.issue_comments == {}
    [created] = [number for number in flow.actions.issues if number != 250]
    assert flow.actions.issues[created][2] == (BACKLOG,)

    flow.actions.assignees = ()
    second = other_ticket(flow)
    flow.record(second)
    flow.dispatcher.followups.park(second)

    assert flow.actions.creates == 1
    assert list(flow.actions.issue_comments) == [created]


def test_an_over_limit_follow_up_never_joins_the_source_issue_its_pr_closes(tmp_path: Path) -> None:
    flow = Flow(tmp_path)
    seed_backlog_issue(flow, number=SOURCE)

    flow.record(flow.ticket())
    flow.dispatcher.followups.park(flow.ticket())

    assert flow.actions.issue_comments == {}
    [created] = [number for number in flow.actions.issues if number != SOURCE]
    assert flow.actions.issues[created][2] == (BACKLOG,)


def test_a_follow_up_within_the_limit_never_joins_a_backlog_issue(tmp_path: Path) -> None:
    flow = Flow(tmp_path)
    seed_backlog_issue(flow)

    detail = park_with_done_wake(flow, flow.ticket())

    assert flow.actions.issue_comments == {}
    [number] = [number for number in flow.actions.issues if number != BACKLOG_ISSUE]
    assert flow.actions.issues[number][2] == ()
    assert detail["followup_issue"] == number


def test_a_raised_limit_keeps_later_findings_off_an_issue_that_is_still_backlog_for_another_ticket(
    tmp_path: Path,
) -> None:
    flow = Flow(tmp_path, **FOLLOWUP_SOURCE)
    seed_backlog_issue(flow)
    with flow.queue.connect() as connection:
        connection.execute("UPDATE followup_filings SET followup_depth = 2 WHERE ticket_id = '41'")
    flow.record(flow.ticket())
    flow.dispatcher.followups.park(flow.ticket())
    assert len(flow.actions.issue_comments[BACKLOG_ISSUE]) == 1

    flow.limit = 2
    detail = park_with_done_wake(flow, flow.ticket(later=True))

    assert len(flow.actions.issue_comments[BACKLOG_ISSUE]) == 1
    [number] = [number for number in flow.actions.issues if number != BACKLOG_ISSUE]
    assert detail["followup_issue"] == number


def test_a_retry_after_the_backlog_issue_was_created_files_no_second_issue(tmp_path: Path) -> None:
    flow = Flow(tmp_path, **FOLLOWUP_SOURCE)
    ticket = flow.ticket()
    flow.record(ticket)
    flow.actions.crash_after_create = True
    with pytest.raises(SystemExit):
        flow.dispatcher.followups.park(ticket)
    [created] = flow.actions.issues

    flow.actions.crash_after_create = False
    flow.actions.bodies = {}
    seed_backlog_issue(flow)
    for _ in range(2):
        flow.dispatcher.followups.park(ticket)

    assert flow.actions.creates == 1
    assert flow.actions.issues[created][2] == (BACKLOG,)
    assert flow.actions.issue_comments == {}
    assert tuple(flow.row()) == (SOURCE, 1, 0, "commented")


def test_a_retry_after_the_backlog_comment_was_added_adds_no_second_one(tmp_path: Path) -> None:
    flow = Flow(tmp_path, **FOLLOWUP_SOURCE)
    seed_backlog_issue(flow)
    ticket = flow.ticket()
    flow.record(ticket)
    flow.actions.crash_after_addition = True
    with pytest.raises(SystemExit):
        flow.dispatcher.followups.park(ticket)

    flow.actions.crash_after_addition = False
    flow.actions.closed.add(BACKLOG_ISSUE)
    for _ in range(2):
        flow.dispatcher.followups.park(ticket)

    assert (flow.actions.creates, flow.actions.additions) == (0, 1)
    assert tuple(flow.row()) == (SOURCE, 1, 0, "commented")


@pytest.mark.parametrize("left", ["closed", "released", "intake-label"])
def test_a_retry_before_the_backlog_comment_was_added_leaves_an_unusable_issue(tmp_path: Path, left: str) -> None:
    flow = Flow(tmp_path, **FOLLOWUP_SOURCE)
    seed_backlog_issue(flow)
    ticket = flow.ticket()
    flow.record(ticket)
    flow.actions.fail_before_addition = True
    flow.dispatcher.followups.park(ticket)
    assert flow.row()["status"] == "pending"

    if left == "closed":
        flow.actions.closed.add(BACKLOG_ISSUE)
    else:
        labels = {"released": (), "intake-label": (BACKLOG, "factory:ready")}[left]
        flow.actions.issues[BACKLOG_ISSUE] = ("Follow-ups from #41 r4", "", labels)
    flow.actions.crash_after_create = True
    with pytest.raises(SystemExit):
        flow.dispatcher.followups.park(ticket)
    flow.actions.crash_after_create = False
    flow.dispatcher.followups.park(ticket)

    assert flow.actions.issue_comments == {}
    [created] = [number for number in flow.actions.issues if number != BACKLOG_ISSUE]
    assert flow.actions.issues[created][2] == (BACKLOG,)
    assert flow.actions.creates == 1
    assert tuple(flow.row()) == (SOURCE, 1, 0, "commented")


def test_a_retry_before_the_backlog_comment_was_added_moves_to_the_newer_backlog_issue(tmp_path: Path) -> None:
    flow = Flow(tmp_path, **FOLLOWUP_SOURCE)
    seed_backlog_issue(flow)
    ticket = flow.ticket()
    flow.record(ticket)
    flow.actions.fail_before_addition = True
    flow.dispatcher.followups.park(ticket)

    flow.actions.closed.add(BACKLOG_ISSUE)
    seed_backlog_issue(flow, number=360)
    flow.dispatcher.followups.park(ticket)

    assert flow.actions.creates == 0
    assert list(flow.actions.issue_comments) == [360]


def addition_below_its_own_backlog_issue(tmp_path: Path, *, delivered: bool, source: str | None = f"#{SOURCE}") -> Flow:
    """The source issue was split from the backlog issue its finding was about to join, closed since."""
    flow = Flow(tmp_path, limit=0 if source is None else 1, lineage={SOURCE: BACKLOG_ISSUE})
    seed_backlog_issue(flow)
    ticket = flow.ticket(source)
    flow.record(ticket)
    if delivered:
        flow.actions.crash_after_addition = True
        with pytest.raises(SystemExit):
            flow.dispatcher.followups.park(ticket)
        flow.actions.crash_after_addition = False
    else:
        flow.actions.fail_before_addition = True
        flow.dispatcher.followups.park(ticket)
    assert flow.row()["status"] == "pending"
    flow.actions.closed.add(BACKLOG_ISSUE)
    return flow


@pytest.mark.parametrize("delivered", [False, True])
def test_a_retried_backlog_comment_stores_a_cycle_only_if_it_was_delivered(tmp_path: Path, delivered: bool) -> None:
    flow = addition_below_its_own_backlog_issue(tmp_path, delivered=delivered)
    assert flow.depths() == (2, 1)

    flow.dispatcher.followups.park(flow.ticket())

    assert flow.row()["status"] == "commented"
    assert flow.depths() == ((CYCLE_DEPTH, CYCLE_DEPTH) if delivered else (2, 1))
    assert list(flow.actions.issue_comments) == ([BACKLOG_ISSUE] if delivered else [])

    flow.actions.closed.update(flow.actions.issues)
    flow.limit = 3
    detail = park_with_done_wake(flow, flow.ticket(later=True))

    created = list(flow.actions.issues)[-1]
    assert flow.actions.issues[created][2] == ((BACKLOG,) if delivered else ())
    assert detail == ({"outcome": "merged"} if delivered else {"outcome": "merged", "followup_issue": created})


@pytest.mark.parametrize("delivered", [False, True])
def test_a_retry_that_learns_its_source_counts_only_a_delivered_backlog_comment(
    tmp_path: Path, delivered: bool
) -> None:
    flow = addition_below_its_own_backlog_issue(tmp_path, delivered=delivered, source=None)
    assert tuple(flow.row()) == (42, 0, 0, "pending")
    record_fed_pr(flow, SOURCE, "42")

    flow.dispatcher.followups.park(flow.ticket(None))

    depths = (CYCLE_DEPTH, CYCLE_DEPTH) if delivered else (2, 1)
    assert tuple(flow.row()) == (SOURCE, *depths, "commented")


@pytest.mark.parametrize("delivered", [False, True])
def test_another_prs_filing_counts_only_a_delivered_backlog_comment(tmp_path: Path, delivered: bool) -> None:
    flow = addition_below_its_own_backlog_issue(tmp_path, delivered=delivered)
    other = replace(other_ticket(flow), source_issue="#360")
    flow.actions.bodies = {360: splits(SOURCE)}
    flow.record(other)

    flow.dispatcher.followups.park(other)

    assert flow.depths(LATER_ID) == ((CYCLE_DEPTH, CYCLE_DEPTH) if delivered else (2, 2))
    assert flow.depths() == (2, 1)


def test_a_retry_before_the_backlog_comment_was_added_still_joins_an_open_issue(tmp_path: Path) -> None:
    flow = Flow(tmp_path, **FOLLOWUP_SOURCE)
    seed_backlog_issue(flow)
    ticket = flow.ticket()
    flow.record(ticket)
    flow.actions.fail_before_addition = True

    for _ in range(3):
        flow.dispatcher.followups.park(ticket)

    assert (flow.actions.creates, flow.actions.additions) == (0, 1)
    assert list(flow.actions.issue_comments) == [BACKLOG_ISSUE]


def test_a_limit_set_between_rounds_keeps_the_earlier_filing_out_of_the_backlog_done_wake(tmp_path: Path) -> None:
    flow = Flow(tmp_path, limit=None, **FOLLOWUP_SOURCE)
    flow.record(flow.ticket())
    flow.dispatcher.followups.park(flow.ticket())

    flow.limit = 1
    detail = park_with_done_wake(flow, flow.ticket(later=True))

    assert [labels for _title, _body, labels in flow.actions.issues.values()] == [(), (BACKLOG,)]
    assert detail == {"outcome": "merged"}


def test_a_verdict_without_follow_ups_after_a_backlog_filing_wakes_without_the_earlier_issue(tmp_path: Path) -> None:
    flow = Flow(tmp_path, limit=None, **FOLLOWUP_SOURCE)
    flow.record(flow.ticket())
    flow.dispatcher.followups.park(flow.ticket())
    flow.limit = 1
    later = flow.ticket(later=True)
    flow.record(later)
    flow.dispatcher.followups.park(later)

    approve = replace(verdict_ticket("APPROVE", 6, (), verdict_id="clean"), factory=later.factory)
    detail = park_with_done_wake(flow, replace(approve, source_issue=later.source_issue))

    assert detail == {"outcome": "merged"}


def test_a_held_backlog_done_wake_stays_unnamed_after_a_later_round_within_the_limit(tmp_path: Path) -> None:
    flow = Flow(tmp_path, **FOLLOWUP_SOURCE)
    capped = flow.ticket()
    flow.record(capped)
    flow.dispatcher.followups.hold_done_wake(capped, capped.comments[0], {"outcome": "merged"})
    later = replace(flow.ticket(later=True), source_issue=f"#{ORIGINAL}")
    flow.record(later, 5)

    flow.dispatcher.followups.park(later)

    assert [labels for _title, _body, labels in flow.actions.issues.values()] == [(BACKLOG,), ()]
    [wake] = [job for job in FakeBot(flow.queue, "grok").drain() if job.request.action == "done"]
    assert "followup_issue" not in json.loads(str(wake.request.detail))


def test_a_limit_past_sqlite_integers_drains_a_ticket_without_filings(tmp_path: Path) -> None:
    flow = Flow(tmp_path, limit=2**63)

    flow.dispatcher.followups.park(flow.ticket())

    assert flow.actions.issues == {}


def test_a_chain_of_follow_ups_leaves_one_promotable_issue(tmp_path: Path) -> None:
    flow = Flow(tmp_path)
    first = replace(flow.ticket(f"#{ORIGINAL}"), ticket_id="41", pr_number="41")
    promoted = park_with_done_wake(flow, first)["followup_issue"]

    flow.actions.bodies = {SOURCE: follows(promoted), 360: follows(SOURCE)}
    second = flow.ticket(later=True)
    flow.record(second, 5)
    flow.dispatcher.followups.park(second)
    third = replace(verdict_ticket("REVISE", 4, (FOLLOWUP_A,), verdict_id="third"), ticket_id="43", pr_number="43")
    third = replace(third, source_issue="#360", factory=second.factory)
    flow.record(third)
    flow.dispatcher.followups.park(third)

    assert [labels for _title, _body, labels in flow.actions.issues.values()] == [(), (BACKLOG,)]
    assert flow.actions.additions == 1
    assert (flow.depths(LATER_ID), flow.depths("third")) == ((1, 0), (2, 0))


def test_a_capped_revise_still_queues_the_fix_for_its_blocking_finding(tmp_path: Path) -> None:
    actions = DepthActions({SOURCE: follows(ORIGINAL)})
    dispatcher, queue = at_round(tmp_path, actions, 4)
    ticket = verdict_ticket("REVISE", 4, ("1. [blocking] lib/d.py:4 crashes on empty input.", FOLLOWUP_B))

    dispatcher.process(
        replace(ticket, source_issue=f"#{SOURCE}", factory=replace(ticket.factory, followup_max_depth=1))
    )

    assert handled_outcome(queue, VERDICT_ID) == "queued-review-fix"
    fix = queue.claim("claude")
    assert fix is not None and fix.request.action == "fix"
    [(_title, body, labels)] = actions.issues.values()
    assert labels == (BACKLOG,)
    assert "[blocking]" not in body


APP = "owner/app"
READY = "factory:ready"
OPERATOR = "maxharris1"
PARKED = 300
PROMOTED = 360
PARKED_PR = 41


class IntakeGitHub(FakeGitHub):
    def __init__(self, bodies: dict[int, tuple[str, str]]) -> None:
        super().__init__()
        self.clock = lambda: 1000.0
        self.titles: dict[int, str] = {}
        self.bodies = bodies
        self.tags: dict[int, tuple[str, ...]] = {}
        self.applied: dict[int, tuple[str, float]] = {}
        self.reads: list[int] = []

    def label(self, number: int, at: float, by: str = OPERATOR) -> None:
        self.tags[number] = (*self.tags.get(number, ()), READY)
        self.applied[number] = (by, at)

    def github_intake(self, repo: str, label: str, takes=None):
        listed = []
        for number, tags in self.tags.items():
            if label in tags:
                by, at = self.applied[number]
                item = intake_issue(number, labels=tags, applied_by=by, body=self.bodies[number][1])
                listed.append(replace(item, applied_at=at, author=self.bodies[number][0]))
        return listed

    def add_labels(self, repo: str, number: int, labels) -> None:
        super().add_labels(repo, number, labels)
        if number in self.tags:
            self.tags[number] = tuple(dict.fromkeys((*self.tags[number], *labels)))

    def remove_issue_label(self, repo: str, number: int, label: str) -> None:
        self._maybe_fail("unlabel")
        self.tags[number] = tuple(name for name in self.tags[number] if name != label)

    def read_followup_issue(self, repo: str, number: int) -> SimpleNamespace:
        self._maybe_fail("read_followup_issue")
        self.reads.append(number)
        author, body = self.bodies.get(number, (OPERATOR, "An original ticket.\n"))
        return SimpleNamespace(author=author, title=self.titles.get(number, ""), body=body)


class FeederIntake:
    def __init__(
        self, tmp_path: Path, bodies: dict[int, tuple[str, str]], *, limit: int | None = 1, mode: str | None = None,
        orch: str = GITHUB_ORCH,
    ) -> None:
        self.github = IntakeGitHub(bodies)
        md = FACTORY_MD
        if limit is not None:
            md = md.replace("review:", f"follow_up:\n  max_depth: {limit}\nreview:")
        if mode is not None:
            md = md.replace("review:", f"mode: {mode}\nreview:")
        self.feeder, self.queue, _, _ = make_feeder(
            tmp_path, orch=orch, github=self.github, factory_text=md
        )
        self.db = tmp_path / "orch.db"
        with self.queue.connect() as connection:
            ensure_followup_filings(connection)

    def legacy_filing(self, number: int, pr: int) -> None:
        with self.queue.connect() as connection:
            connection.execute(
                "INSERT INTO followup_filings (repo, ticket_id, comment_id, round, title, body, labels, status, "
                "issue_number, created_at) VALUES (?, ?, 'old', 4, 't', 'b', '[]', 'commented', ?, 1)",
                (APP, str(pr), number),
            )

    def fed_before(self, number: int, pr: int) -> None:
        with self.queue.connect() as connection:
            connection.execute(
                "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk, issue_created_at, "
                "branch, pr_number, ticket_id, first_seen_at, seen_at) "
                "VALUES (?, ?, 'github', 't', 'claude', 'done', 'low', 1, 'b', ?, ?, 1, 1)",
                (APP, str(number), str(pr), str(pr)),
            )

    def filings(self) -> list[tuple[int, int, int]]:
        with self.queue.connect() as connection:
            stored = connection.execute("SELECT source_issue, followup_depth, split_depth FROM followup_filings")
            return [tuple(row) for row in stored]

    def fed(self) -> int:
        return len(self.feeder.feed_once().fed)

    def notices(self, number: int) -> list[str]:
        return [comment.body for comment in self.github.posted.get((APP, number), [])]


def past_the_cap(tmp_path: Path, **options) -> FeederIntake:
    bodies = {PROMOTED: follows(SOURCE, OPERATOR), SOURCE: follows(ORIGINAL, OPERATOR)}
    intake = FeederIntake(tmp_path, bodies, **options)
    intake.github.label(PROMOTED, at=100.0)
    return intake


@pytest.mark.parametrize("mode", [None, "hardening"])
def test_intake_parks_an_over_limit_issue_once_and_a_trusted_relabel_releases_it(
    tmp_path: Path, mode: str | None
) -> None:
    intake = past_the_cap(tmp_path, mode=mode)

    assert [intake.fed(), intake.fed()] == [0, 0]

    assert intake.github.tags[PROMOTED] == (BACKLOG,)
    [notice] = intake.notices(PROMOTED)
    assert "follow-up depth 2 and `follow_up.max_depth` is 1" in notice
    assert not intake.github.pulls

    intake.github.label(PROMOTED, at=200.0)

    assert [intake.fed(), intake.fed()] == [1, 0]
    assert intake.github.tags[PROMOTED] == (READY,)
    assert len(intake.notices(PROMOTED)) == 1


def test_an_untrusted_relabel_does_not_release_a_parked_issue(tmp_path: Path) -> None:
    intake = past_the_cap(tmp_path)
    assert intake.fed() == 0

    intake.github.label(PROMOTED, at=200.0, by="stranger")

    assert intake.fed() == 0
    assert not intake.github.pulls


def test_a_park_that_failed_midway_finishes_without_counting_as_a_release(tmp_path: Path) -> None:
    intake = past_the_cap(tmp_path, mode="hardening")
    intake.github.fail["unlabel"] = 1

    report = intake.feeder.feed_once()
    assert (len(report.fed), report.errors) == (0, 1)
    assert intake.github.tags[PROMOTED] == (READY, BACKLOG)

    assert intake.fed() == 0
    assert intake.github.tags[PROMOTED] == (BACKLOG,)
    assert len(intake.notices(PROMOTED)) == 1


@pytest.mark.parametrize(
    ("limit", "body", "parked"),
    [
        pytest.param(1, "An original ticket.", False, id="original"),
        pytest.param(0, "An original ticket.", False, id="original-at-zero"),
        pytest.param(1, f"Follow-up of #{ORIGINAL}", False, id="first-follow-up"),
        pytest.param(0, f"Follow-up of #{ORIGINAL}", True, id="first-follow-up-at-zero"),
        pytest.param(1, f"Follow-up of #{PROMOTED}", True, id="cycle"),
    ],
)
def test_intake_parks_only_past_the_limit(tmp_path: Path, limit: int, body: str, parked: bool) -> None:
    intake = FeederIntake(tmp_path, {PROMOTED: (OPERATOR, body)}, limit=limit)
    intake.github.label(PROMOTED, at=100.0)

    assert intake.fed() == (0 if parked else 1)
    assert len(intake.notices(PROMOTED)) == parked


def test_an_unset_limit_feeds_a_deep_follow_up_and_reads_no_issue(tmp_path: Path) -> None:
    intake = past_the_cap(tmp_path, limit=None)

    assert intake.fed() == 1
    assert intake.github.reads == []


@pytest.mark.parametrize("delivered", [False, True])
def test_intake_counts_a_pending_backlog_comment_only_once_it_was_delivered(tmp_path: Path, delivered: bool) -> None:
    intake = FeederIntake(tmp_path, {PROMOTED: splits(PARKED, OPERATOR), PARKED: (OPERATOR, "An original ticket.")})
    intake.github.label(PROMOTED, at=100.0)
    intake.legacy_filing(PARKED, PARKED_PR)
    with intake.queue.connect() as connection:
        connection.execute(
            "UPDATE followup_filings SET status = 'pending', source_issue = ?, followup_depth = 1, split_depth = 1",
            (PROMOTED,),
        )
    if delivered:
        intake.github.post_comment(APP, PARKED, f"{followup_marker('old')}\nThe findings.")

    assert intake.fed() == (0 if delivered else 1)
    assert len(intake.notices(PROMOTED)) == delivered


def test_intake_holds_an_issue_whose_ancestry_it_cannot_read(tmp_path: Path) -> None:
    intake = past_the_cap(tmp_path)
    intake.github.fail["read_followup_issue"] = 1

    report = intake.feeder.feed_once()
    assert (len(report.fed), report.errors) == (0, 1)
    assert intake.github.tags[PROMOTED] == (READY,)

    assert intake.fed() == 0
    assert intake.github.tags[PROMOTED] == (BACKLOG,)


def test_a_feed_begun_before_the_limit_was_set_goes_on(tmp_path: Path) -> None:
    intake = past_the_cap(tmp_path)
    intake.fed_before(PROMOTED, 77)

    intake.fed()

    assert intake.github.tags[PROMOTED] == (READY,)
    assert intake.notices(PROMOTED) == []


def test_a_release_covers_the_parts_of_the_issue_but_not_its_follow_ups(tmp_path: Path) -> None:
    intake = past_the_cap(tmp_path)
    intake.fed()
    intake.github.label(PROMOTED, at=200.0)
    assert intake.fed() == 1
    part, follow_up = 361, 362
    intake.github.bodies[part] = splits(PROMOTED, OPERATOR)
    intake.github.bodies[follow_up] = follows(PROMOTED, OPERATOR)
    intake.github.label(part, at=300.0)
    intake.github.label(follow_up, at=300.0)

    intake.fed()

    assert str(part) in feeder_rows(intake.db)
    assert (intake.notices(part), len(intake.notices(follow_up))) == ([], 1)


def test_a_release_does_not_cover_a_follow_up_whose_body_kept_a_split_line(tmp_path: Path) -> None:
    intake = past_the_cap(tmp_path)
    intake.fed()
    intake.github.label(PROMOTED, at=200.0)
    assert intake.fed() == 1
    part, follow_up = 361, 362
    intake.github.bodies[part] = splits(PROMOTED, OPERATOR)
    intake.github.bodies[follow_up] = (OPERATOR, follows(part)[1] + splits(PROMOTED)[1])
    intake.github.label(follow_up, at=300.0)

    intake.fed()

    [notice] = intake.notices(follow_up)
    assert "follow-up depth 3" in notice


def test_intake_recovers_a_legacy_filing_from_the_feeders_pr_row_and_stores_it(tmp_path: Path) -> None:
    intake = FeederIntake(
        tmp_path, {PROMOTED: follows(PARKED, OPERATOR), SOURCE: follows(ORIGINAL, OPERATOR)}
    )
    intake.legacy_filing(PARKED, PARKED_PR)
    intake.fed_before(SOURCE, PARKED_PR)
    intake.github.label(PROMOTED, at=100.0)

    assert intake.fed() == 0

    [notice] = intake.notices(PROMOTED)
    assert "follow-up depth 2 " in notice
    assert intake.filings() == [(SOURCE, 1, 0)]

    intake.github.bodies[SOURCE] = (OPERATOR, "Updated source body")
    second = 361
    intake.github.bodies[second] = follows(PARKED, OPERATOR)
    intake.github.label(second, at=100.0)

    assert intake.fed() == 0
    assert "follow-up depth 2 " in intake.notices(second)[0]


def test_intake_replaces_a_depth_stored_for_the_prs_own_number_and_keeps_it(tmp_path: Path) -> None:
    first, second = PROMOTED, 361
    intake = FeederIntake(
        tmp_path,
        {
            first: follows(PARKED, OPERATOR), second: follows(PARKED, OPERATOR),
            SOURCE: follows(ORIGINAL, OPERATOR),
        },
    )
    intake.legacy_filing(PARKED, PARKED_PR)
    with intake.queue.connect() as connection:
        connection.execute(
            "UPDATE followup_filings SET source_issue = ?, followup_depth = 0, split_depth = 0", (PARKED_PR,)
        )
    intake.fed_before(SOURCE, PARKED_PR)
    intake.github.label(first, at=100.0)

    assert intake.fed() == 0
    assert intake.filings() == [(SOURCE, 1, 0)]

    intake.github.bodies[SOURCE] = (OPERATOR, "Updated source body")
    intake.github.label(second, at=100.0)

    assert intake.fed() == 0
    assert "follow-up depth 2 " in intake.notices(second)[0]
    assert intake.filings() == [(SOURCE, 1, 0)]
    assert not intake.github.pulls


def test_intake_saves_the_depths_for_every_issue_filed_from_the_same_pr(tmp_path: Path) -> None:
    second, other_parked = 361, 301
    intake = FeederIntake(
        tmp_path,
        {
            PROMOTED: follows(PARKED, OPERATOR), second: follows(other_parked, OPERATOR),
            SOURCE: follows(ORIGINAL, OPERATOR),
        },
    )
    intake.legacy_filing(PARKED, PARKED_PR)
    with intake.queue.connect() as connection:
        connection.execute("UPDATE followup_filings SET comment_id = 'older'")
    intake.legacy_filing(other_parked, PARKED_PR)
    intake.fed_before(SOURCE, PARKED_PR)
    intake.github.label(PROMOTED, at=100.0)

    assert intake.fed() == 0
    assert intake.filings() == [(SOURCE, 1, 0)] * 2

    intake.github.bodies[SOURCE] = (OPERATOR, "Updated source body")
    intake.github.label(second, at=100.0)

    assert intake.fed() == 0
    assert "follow-up depth 2 " in intake.notices(second)[0]


@pytest.mark.parametrize(("author", "parked"), [(OPERATOR, True), ("stranger", False)])
def test_intake_recovers_a_lost_filing_from_a_trusted_follow_up_marker(
    tmp_path: Path, author: str, parked: bool
) -> None:
    title, body = followup_issue(APP, PARKED_PR, 4, "https://x.test/1", "old", (FOLLOWUP_A,), "low")
    intake = FeederIntake(
        tmp_path,
        {PROMOTED: follows(PARKED, OPERATOR), PARKED: (author, body), SOURCE: follows(ORIGINAL, OPERATOR)},
    )
    intake.github.titles[PARKED] = title
    intake.fed_before(SOURCE, PARKED_PR)
    intake.github.label(PROMOTED, at=100.0)

    assert intake.fed() == (0 if parked else 1)
    assert ["follow-up depth 2 " in notice for notice in intake.notices(PROMOTED)] == [True] * parked


@pytest.mark.parametrize(("author", "depth"), [(OPERATOR, 1), ("stranger", 0)])
def test_intake_recovers_a_promotion_that_names_its_parked_issue_only_in_prose(
    tmp_path: Path, author: str, depth: int
) -> None:
    parked, promoted = 170, 250
    title, body = followup_issue(APP, 156, 1, "https://x.test/1", "old", (FOLLOWUP_A,), "low")
    intake = FeederIntake(
        tmp_path,
        {
            PROMOTED: follows(PARKED, OPERATOR), promoted: parked_on(parked, OPERATOR), parked: (author, body),
        },
    )
    intake.github.titles[parked] = title
    intake.fed_before(100, 156)
    intake.fed_before(promoted, 275)
    intake.legacy_filing(PARKED, 275)
    intake.github.label(PROMOTED, at=100.0)

    assert intake.fed() == (0 if depth else 1)
    assert intake.filings() == [(promoted, depth, 0)]


def test_intake_checks_the_ancestry_again_while_a_feed_waits(tmp_path: Path) -> None:
    intake = FeederIntake(tmp_path, {PROMOTED: follows(SOURCE, OPERATOR)})
    intake.github.label(PROMOTED, at=100.0)
    with intake.queue.connect() as connection:
        intake_pause.pause(connection, actor=OPERATOR, now=1.0)
    assert (intake.fed(), intake.notices(PROMOTED)) == (0, [])

    intake.github.bodies[SOURCE] = follows(ORIGINAL, OPERATOR)
    with intake.queue.connect() as connection:
        intake_pause.resume(connection)

    assert intake.fed() == 0
    assert intake.github.tags[PROMOTED] == (BACKLOG,)
    assert not intake.github.pulls


def test_a_waiting_original_costs_no_issue_read(tmp_path: Path) -> None:
    intake = FeederIntake(tmp_path, {PROMOTED: (OPERATOR, "An original ticket.")})
    intake.github.label(PROMOTED, at=100.0)

    assert intake.fed() == 1
    assert intake.github.reads == []


def test_a_depth_park_also_keeps_an_issue_out_of_natural_intake_until_its_release(tmp_path: Path) -> None:
    idea, rough, filed_over_limit = "factory:idea", 370, 371
    intake = past_the_cap(tmp_path, orch=GITHUB_NATURAL_ORCH)
    intake.github.tags[PROMOTED] = (READY, idea)
    intake.github.bodies[rough] = (OPERATOR, "A rough idea.")
    intake.github.tags[rough] = (idea,)
    intake.github.applied[rough] = (OPERATOR, 100.0)
    intake.github.bodies[filed_over_limit] = (OPERATOR, "Parked by the dispatcher.")
    intake.github.tags[filed_over_limit] = (idea, BACKLOG)
    intake.github.applied[filed_over_limit] = (OPERATOR, 100.0)

    reports = [intake.feeder.feed_once() for _ in range(2)]

    assert [(len(report.fed), report.natural_queued) for report in reports] == [(0, 1), (0, 0)]
    assert intake.github.tags[PROMOTED] == (idea, BACKLOG)
    assert len(intake.github.pulls) == 1

    intake.github.label(PROMOTED, at=200.0)

    assert intake.fed() == 1


IDEA = "factory:idea"


def rough_follow_up(tmp_path: Path, **options) -> FeederIntake:
    """A legacy follow-up issue of a follow-up, carrying only the natural intake label."""
    title, body = followup_issue(APP, PARKED_PR, 4, "https://x.test/1", "old", (FOLLOWUP_A,), "low")
    intake = FeederIntake(
        tmp_path, {PARKED: (OPERATOR, body), SOURCE: follows(ORIGINAL, OPERATOR)}, orch=GITHUB_NATURAL_ORCH, **options
    )
    intake.github.titles[PARKED] = title
    intake.fed_before(SOURCE, PARKED_PR)
    intake.legacy_filing(PARKED, PARKED_PR)
    intake.github.tags[PARKED] = (IDEA,)
    intake.github.applied[PARKED] = (OPERATOR, 100.0)
    return intake


def natural_jobs(intake: FeederIntake) -> int:
    with intake.queue.connect() as connection:
        return connection.execute("SELECT COUNT(*) FROM jobs WHERE action = 'intake-clarify'").fetchone()[0]


def test_natural_intake_parks_an_over_limit_follow_up_until_a_trusted_intake_label(tmp_path: Path) -> None:
    intake = rough_follow_up(tmp_path)

    reports = [intake.feeder.feed_once() for _ in range(2)]

    assert [(len(report.fed), report.natural_queued, report.errors) for report in reports] == [(0, 0, 0)] * 2
    assert (intake.github.pulls, natural_jobs(intake)) == ({}, 0)
    assert intake.filings() == [(SOURCE, 1, 0)]
    assert intake.github.tags[PARKED] == (IDEA, BACKLOG)
    [notice] = intake.notices(PARKED)
    assert "follow-up depth 2 " in notice
    assert f"a trusted login adds `{READY}`" in notice

    intake.github.applied[PARKED] = (OPERATOR, 150.0)
    intake.github.tags[PARKED] = (IDEA,)
    assert intake.feeder.feed_once().natural_queued == 0
    assert (intake.github.pulls, intake.github.tags[PARKED]) == ({}, (IDEA, BACKLOG))

    intake.github.statuses[github_ref(APP, PARKED_PR)] = RefStatus(Progress.DONE)
    intake.github.label(PARKED, at=200.0)
    assert intake.fed() == 1
    assert len(intake.notices(PARKED)) == 1


@pytest.mark.parametrize("options", [{"limit": 2}, {"limit": None}])
def test_natural_intake_takes_a_follow_up_within_the_limit(tmp_path: Path, options: dict[str, int | None]) -> None:
    intake = rough_follow_up(tmp_path, **options)

    report = intake.feeder.feed_once()

    assert (report.natural_queued, natural_jobs(intake), len(intake.github.pulls)) == (1, 1, 1)
    assert intake.notices(PARKED) == []


@pytest.mark.parametrize("step", ["read_followup_issue", "post_issue_comment_once", "add_labels"])
def test_natural_intake_retries_a_depth_check_or_park_that_failed(tmp_path: Path, step: str) -> None:
    intake = rough_follow_up(tmp_path)
    fake = intake.github
    real = getattr(fake, step)

    def fail_once(*args):
        setattr(fake, step, real)
        raise RuntimeError("transient")

    setattr(fake, step, fail_once)

    reports = [intake.feeder.feed_once() for _ in range(2)]

    assert [(report.natural_queued, report.errors) for report in reports] == [(0, 1), (0, 0)]
    assert (fake.pulls, fake.tags[PARKED], len(intake.notices(PARKED))) == ({}, (IDEA, BACKLOG), 1)


def record_fed_pr(flow: Flow, issue: int, pr: str) -> None:
    with flow.queue.connect() as connection:
        ensure_tables(connection)
        connection.execute(
            "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk, issue_created_at, "
            "pr_number, first_seen_at, seen_at) VALUES (?, ?, 'github', 't', 'claude', 'done', 'low', 1, ?, 1, 1)",
            (REPO, str(issue), pr),
        )


def store_depths(flow: Flow, stored: tuple[int | None, int | None, int | None]) -> None:
    with flow.queue.connect() as connection:
        connection.execute(
            "UPDATE followup_filings SET source_issue = ?, followup_depth = ?, split_depth = ? WHERE comment_id = ?",
            (*stored, VERDICT_ID),
        )


def test_a_drain_recovers_a_legacy_filing_from_the_feeders_pr_row(tmp_path: Path) -> None:
    flow = Flow(tmp_path, parked={SOURCE: None}, bodies={20: follows(ORIGINAL)})
    record_fed_pr(flow, 20, f"9{SOURCE}")

    assert flow.file() == (2, 0)


def test_a_drain_stores_the_feeders_issue_for_a_pr_that_names_no_source(tmp_path: Path) -> None:
    flow = Flow(tmp_path, bodies={20: follows(ORIGINAL)})
    record_fed_pr(flow, 20, "42")
    ticket = flow.ticket(None)
    flow.record(ticket)
    with flow.queue.connect() as connection:
        connection.execute("UPDATE followup_filings SET source_issue = 42")

    flow.dispatcher.followups.park(ticket)

    assert tuple(flow.row()) == (20, 1, 0, "commented")
    [(_title, _body, labels)] = flow.actions.issues.values()
    assert labels == (BACKLOG,)


def drain_on(intake: FeederIntake) -> Followups:
    """The dispatcher's follow-up drain on the feeder's database and issues."""
    actions = DepthActions(intake.github.bodies)
    actions.read_followup_issue = intake.github.read_followup_issue
    actions.issues[PARKED] = ("Follow-ups from #41 r4", "", ())
    dispatcher = Dispatcher(
        intake.db, intake.queue, trusted_logins={"github": {OPERATOR: {"grok-bot"}}}, review_actions=actions,
        grok_delivery=FakeGrokDelivery(),
    )
    return dispatcher.followups


@pytest.mark.parametrize("stored", [None, (PARKED_PR, 0, 0)], ids=["null", "prs-own-number"])
def test_a_drain_saves_the_depths_of_the_filings_it_walks_through(
    tmp_path: Path, stored: tuple[int, int, int] | None
) -> None:
    first, second, first_pr = PROMOTED, 361, 77
    intake = FeederIntake(
        tmp_path,
        {
            first: follows(PARKED, OPERATOR), second: follows(PARKED, OPERATOR),
            SOURCE: follows(ORIGINAL, OPERATOR),
        },
    )
    intake.legacy_filing(PARKED, PARKED_PR)
    if stored is not None:
        with intake.queue.connect() as connection:
            connection.execute(
                "UPDATE followup_filings SET source_issue = ?, followup_depth = ?, split_depth = ?", stored
            )
    intake.fed_before(SOURCE, PARKED_PR)
    intake.fed_before(first, first_pr)
    followups = drain_on(intake)
    ticket = verdict_ticket("REVISE", 4, (FOLLOWUP_A,))
    ticket = replace(
        ticket, repo=APP, ticket_id=str(first_pr), pr_number=str(first_pr), source_issue=None,
        factory=replace(ticket.factory, followup_max_depth=1),
    )
    with intake.queue.connect() as connection:
        followups.record(connection, ticket, ticket.comments[0], 4)

    followups.park(ticket)

    assert intake.filings() == [(SOURCE, 1, 0), (first, 2, 0)]

    intake.github.bodies[SOURCE] = (OPERATOR, "Updated source body")
    intake.github.label(second, at=100.0)

    assert intake.fed() == 0
    assert "follow-up depth 2 " in intake.notices(second)[0]
    assert not intake.github.pulls


@pytest.mark.parametrize("stored", [(42, None, None), (42, 0, 0)], ids=["null", "prs-own-number"])
def test_a_retry_applies_the_limit_to_a_pending_filing_stored_for_the_prs_own_number(
    tmp_path: Path, stored: tuple[int, int | None, int | None]
) -> None:
    flow = Flow(tmp_path, bodies={20: follows(ORIGINAL)})
    record_fed_pr(flow, 20, "42")
    ticket = flow.ticket(None)
    flow.record(ticket)
    store_depths(flow, stored)

    detail = park_with_done_wake(flow, ticket)

    assert tuple(flow.row()) == (20, 1, 0, "commented")
    [(_title, _body, labels)] = flow.actions.issues.values()
    assert labels == (BACKLOG,)
    assert detail == {"outcome": "merged"}


def test_a_retry_after_the_comment_was_added_still_resolves_the_prs_own_number(tmp_path: Path) -> None:
    flow = Flow(tmp_path, bodies={20: follows(ORIGINAL)})
    seed_backlog_issue(flow, labels=())
    record_fed_pr(flow, 20, "42")
    ticket = flow.ticket(None)
    flow.record(ticket)
    store_depths(flow, (42, 0, 0))
    with flow.queue.connect() as connection:
        connection.execute(
            "UPDATE followup_filings SET issue_number = ? WHERE comment_id = ?", (BACKLOG_ISSUE, VERDICT_ID)
        )
        connection.execute("UPDATE followup_filings SET followup_depth = 0 WHERE ticket_id = '41'")
    flow.actions.issue_comments[BACKLOG_ISSUE] = [followup_marker(VERDICT_ID)]

    detail = park_with_done_wake(flow, ticket)

    assert tuple(flow.row()) == (20, 1, 0, "commented")
    assert (flow.actions.creates, flow.actions.additions) == (0, 0)
    assert detail == {"outcome": "merged"}


@pytest.mark.parametrize(
    "stored", [(None, None, None), (42, None, None), (42, 0, 0), (20, None, None)],
    ids=["no-source", "own-number-null", "own-number", "source-null"],
)
def test_a_later_round_saves_the_depths_for_the_prs_earlier_filings(
    tmp_path: Path, stored: tuple[int | None, int | None, int | None]
) -> None:
    flow = Flow(tmp_path, limit=None, bodies={20: follows(ORIGINAL)})
    record_fed_pr(flow, 20, "42")
    flow.record(flow.ticket(None))
    flow.dispatcher.followups.park(flow.ticket(None))
    store_depths(flow, stored)

    flow.limit = 1
    later = flow.ticket(None, later=True)
    flow.record(later, 5)
    flow.dispatcher.followups.park(later)

    assert tuple(flow.row()) == (20, 1, 0, "commented")
    assert tuple(flow.row(LATER_ID)) == (20, 1, 0, "commented")


def test_a_later_round_leaves_an_earlier_filing_from_another_source_alone(tmp_path: Path) -> None:
    flow = Flow(tmp_path, limit=None, **FOLLOWUP_SOURCE)
    flow.record(flow.ticket(f"#{ORIGINAL}"))
    flow.dispatcher.followups.park(flow.ticket(f"#{ORIGINAL}"))

    flow.limit = 1
    later = flow.ticket(later=True)
    flow.record(later, 5)
    flow.dispatcher.followups.park(later)

    assert tuple(flow.row()) == (ORIGINAL, None, None, "commented")
    assert tuple(flow.row(LATER_ID)) == (SOURCE, 1, 0, "commented")


def test_a_recovered_filing_without_the_backlog_label_does_not_hide_an_older_backlog_issue(tmp_path: Path) -> None:
    legacy = 345
    flow = Flow(tmp_path, parked={legacy: 20}, bodies={SOURCE: follows(legacy), 20: follows(ORIGINAL)})
    flow.actions.issues[legacy] = ("Follow-ups from #9345 r4", "", ())
    seed_backlog_issue(flow)

    flow.record(flow.ticket())
    flow.dispatcher.followups.park(flow.ticket())

    assert tuple(flow.row("old")) == (20, 1, 0, "commented")
    assert flow.actions.creates == 0
    assert list(flow.actions.issue_comments) == [BACKLOG_ISSUE]


def test_a_retry_keeps_the_depths_stored_for_a_pr_the_feeder_does_not_know(tmp_path: Path) -> None:
    flow = Flow(tmp_path)
    ticket = flow.ticket(None)
    flow.record(ticket)
    store_depths(flow, (42, 0, 0))

    detail = park_with_done_wake(flow, ticket)

    assert tuple(flow.row()) == (42, 0, 0, "commented")
    assert flow.actions.reads == []
    [(number, (_title, _body, labels))] = flow.actions.issues.items()
    assert (labels, detail["followup_issue"]) == ((), number)
