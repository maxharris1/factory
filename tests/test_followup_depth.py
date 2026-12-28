from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib.dispatch.plan import CYCLE_DEPTH
from lib.dispatch.schema import ensure_followup_filings
from lib.dispatch.types import TrackedTicket
from lib.followups import followup_parent
from lib.orch_yml import Intake, Project
from tests.test_dispatcher import setup
from tests.test_followup_findings import FOLLOWUP_A, FOLLOWUP_C, LATER_ID, VERDICT_ID, FollowupActions, verdict_ticket
from tests.test_hooks import FakeBot

REPO = "owner/repo"
TRUSTED = "grok-login"
ORIGINAL = 10
SOURCE = 350
REALISTIC_CAP = 50


def follows(parent: int, author: str = TRUSTED) -> tuple[str, str]:
    return author, f"Follow-up of #{parent}\n\n## Goal\nFix it.\n"


def splits(parent: int, author: str = TRUSTED) -> tuple[str, str]:
    return author, f"Split from #{parent}\n\n## Goal\nBuild it.\n"


class DepthActions(FollowupActions):
    def __init__(self, bodies: dict[int, tuple[str, str]]) -> None:
        super().__init__()
        self.bodies = bodies
        self.reads: list[int] = []
        self.read_error: Exception | None = None

    def read_followup_issue(self, repo: str, number: int) -> SimpleNamespace:
        assert repo == REPO
        if self.read_error is not None:
            error, self.read_error = self.read_error, None
            raise error
        self.reads.append(number)
        author, body = self.bodies.get(number, (TRUSTED, "An original ticket.\n"))
        return SimpleNamespace(author=author, body=body, assignees=())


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
