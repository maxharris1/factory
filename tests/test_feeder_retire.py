"""Retire abandoned feeder rows (issue #1299): a fed or done row whose ticket
was abandoned, or whose PR (open, closed or merged, released or not) carries
orch:state/abandoned, leaves fed/done, stops holding its Touches paths and is
never fed again."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

import lib.feeder.runner as feeder_module
from lib.dispatch.bookkeeping import bookkeeping_write
from lib.dispatch.constants import SETTLE_CLEARS
from lib.dispatch.helpers import record_own_close

from lib.feeder_gates import Progress, RefStatus, source_issue_closed_reason
from lib.queue import SQLiteJobQueue
from lib.status import SQLiteStatusReader, build_status, render
from tests.merge_queue_support import Board, sha
from tests.test_dispatcher import FakeGrokDelivery, FakeReviewActions, RaisingGrokDelivery
from tests.test_feeder import FeederSource, dispatcher_for, issue, make_feeder, rows
from tests.test_feeder_gates import CLOSED_PULL, HOME, MERGED, OPEN_PULL, ref
from tests.test_feeder_idle import _job

LABELLED = RefStatus(Progress.OPEN, is_pull=True, abandoned=True)
NOT_PLANNED = RefStatus(Progress.UNFINISHED, detail="closed as not planned")
COMPLETED = RefStatus(Progress.DONE)
PATH = "lib/codex_rollout.py"


def _state(tmp_path: Path, number: int, workflow: str, *, split: bool = False) -> None:
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state, gate_count, stuck) "
            "VALUES (?, ?, ?, 0, 0) ON CONFLICT(repo, ticket_id) "
            "DO UPDATE SET workflow_state = excluded.workflow_state",
            (HOME, str(number), workflow),
        )
        connection.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
            "VALUES (?, ?, 'plan-check', ?, 1, ?)",
            (HOME, str(number), workflow, "plan-auto-split" if split else "poll"),
        )


def _fed_holder(tmp_path: Path, *, done: bool = True):
    """#1 fed as PR 501 holding lib/x.py; #2 waits on that hold."""
    feeder, queue, github, _ = make_feeder(tmp_path, box=3)
    dispatcher_for(tmp_path, queue)
    github.issues[HOME] = [issue(1, created_at=1.0, body="Touches: lib/x.py"),
                           issue(2, created_at=2.0, body="Touches: lib/x.py")]
    github.statuses = {ref(501): OPEN_PULL}
    (fed,) = feeder.feed_once().fed
    assert fed.ticket_id == "501"
    if done:
        _job(queue, "501")
    assert feeder.feed_once().fed == ()
    assert rows(tmp_path / "orch.db")["1"]["state"] == ("done" if done else "fed")
    assert rows(tmp_path / "orch.db")["2"]["state"] == "waiting-blocked"
    return feeder, queue, github


def _status(tmp_path: Path) -> str:
    reader = SQLiteStatusReader(tmp_path / "orch.db")
    return render(build_status(reader, reader, clock=lambda: 20_000,
                               feeder=reader.feeder(), attention=reader.attention()))


def test_a_done_auto_split_parent_becomes_split_parent_and_frees_its_paths(tmp_path: Path) -> None:
    feeder, _, _ = _fed_holder(tmp_path)
    _state(tmp_path, 501, "abandoned", split=True)

    report = feeder.feed_once()

    parent = rows(tmp_path / "orch.db")["1"]
    assert (parent["state"], parent["released"]) == ("split-parent", 1)
    assert parent["waiting_reason"] == "split into parts on PR #501"
    assert [item.ticket_id for item in report.fed] == ["502"]
    assert rows(tmp_path / "orch.db")["2"]["state"] == "fed"
    output = _status(tmp_path)
    assert "owner/app#1 split into parts, not fed -> PR #501" in output
    assert "#1 fed, job queued" not in output


def test_a_fed_row_whose_ticket_was_abandoned_is_retired(tmp_path: Path) -> None:
    feeder, _, _ = _fed_holder(tmp_path, done=False)
    _state(tmp_path, 501, "abandoned")

    assert [item.ticket_id for item in feeder.feed_once().fed] == ["502"]

    row = rows(tmp_path / "orch.db")["1"]
    assert (row["state"], row["released"], row["waiting_reason"]) == ("abandoned", 1, "ticket abandoned")
    assert "owner/app#1 abandoned, not fed -> PR #501" in _status(tmp_path)


def test_an_abandoned_ticket_is_never_fed_again(tmp_path: Path) -> None:
    feeder, _, github = _fed_holder(tmp_path)
    _state(tmp_path, 501, "abandoned", split=True)
    feeder.feed_once()
    calls = len(github.calls)
    posted = {key: len(items) for key, items in github.posted.items()}

    for _ in range(2):
        assert feeder.feed_once().fed == ()

    assert [call for call in github.calls[calls:] if call.startswith(("pull:", "branch:"))] == []
    assert {key: len(items) for key, items in github.posted.items()} == posted
    assert rows(tmp_path / "orch.db")["1"]["state"] == "split-parent"


def test_a_done_row_of_a_live_ticket_keeps_its_hold(tmp_path: Path) -> None:
    feeder, _, _ = _fed_holder(tmp_path)
    _state(tmp_path, 501, "building")

    assert feeder.feed_once().fed == ()

    assert (rows(tmp_path / "orch.db")["1"]["state"], rows(tmp_path / "orch.db")["1"]["released"]) == ("done", 0)
    assert rows(tmp_path / "orch.db")["2"]["state"] == "waiting-blocked"


def test_a_pr_labelled_abandoned_releases_its_hold(tmp_path: Path) -> None:
    feeder, _, github = _fed_holder(tmp_path)
    _state(tmp_path, 501, "building")
    github.statuses[ref(501)] = LABELLED

    assert [item.ticket_id for item in feeder.feed_once().fed] == ["502"]

    row = rows(tmp_path / "orch.db")["1"]
    assert (row["state"], row["released"]) == ("abandoned", 1)
    assert "#1 fed, job queued" not in _status(tmp_path)


def test_a_labelled_pr_retires_a_done_row_that_holds_nothing(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, box=3)
    dispatcher_for(tmp_path, queue)
    github.issues[HOME] = [issue(1, body="No paths named.")]
    (fed,) = feeder.feed_once().fed
    _job(queue, fed.ticket_id)
    feeder.feed_once()
    assert rows(tmp_path / "orch.db")["1"]["state"] == "done"
    github.statuses = {ref(int(fed.ticket_id)): LABELLED}

    feeder.feed_once()

    assert rows(tmp_path / "orch.db")["1"]["state"] == "abandoned"


PARENTS = {1191: 1195, 1192: 1200, 1206: 1214, 1207: 1213, 1208: 1215, 1254: 1258, 1276: 1284, 1064: 1099}


def _seed_parents(queue: SQLiteJobQueue) -> None:
    with queue.connect() as connection:
        for number, pull in PARENTS.items():
            connection.execute(
                "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk,"
                " issue_created_at, branch, pr_number, ticket_id, first_seen_at, seen_at, fed_at,"
                " touches, released) VALUES (?, ?, 'github', 't', 'claude', 'done', 'high', 1, ?, ?, ?,"
                " 1, 1, 1, ?, 0)",
                (HOME, str(number), f"factory/issue-{number}", str(pull), str(pull), f'["{PATH}"]'),
            )
            connection.execute(
                "INSERT INTO ticket_state (repo, ticket_id, workflow_state, gate_count, stuck)"
                " VALUES (?, ?, 'abandoned', 0, 0)",
                (HOME, str(pull)),
            )
            connection.execute(
                "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source)"
                " VALUES (?, ?, 'plan-check', 'abandoned', 1, 'plan-auto-split')",
                (HOME, str(pull)),
            )


def test_eight_abandoned_parents_free_a_blocked_ticket_on_the_next_poll(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, box=3)
    dispatcher_for(tmp_path, queue)
    _seed_parents(queue)
    github.issues[HOME] = [issue(number, created_at=1.0, body=f"Touches: {PATH}") for number in PARENTS]
    github.issues[HOME].append(issue(1290, created_at=2.0, body=f"Touches: {PATH}"))
    github.statuses = {ref(pull): OPEN_PULL for pull in PARENTS.values()}

    report = feeder.feed_once()

    found = rows(tmp_path / "orch.db")
    assert {str(n): (found[str(n)]["state"], found[str(n)]["released"]) for n in PARENTS} == {
        str(n): ("split-parent", 1) for n in PARENTS
    }
    assert len(report.fed) == 1
    assert found["1290"]["state"] == "fed"
    assert [call for call in github.calls if call.startswith("pull:")] == [f"pull:{HOME}:{report.fed[0].ticket_id}"]
    output = _status(tmp_path)
    assert "fed, job queued" not in output
    for number, pull in PARENTS.items():
        assert f"owner/app#{number} split into parts, not fed -> PR #{pull}" in output


def _done_row(tmp_path: Path):
    feeder, queue, github, _ = make_feeder(tmp_path, box=3)
    dispatcher_for(tmp_path, queue)
    github.issues[HOME] = [issue(1, body="No paths named.")]
    (fed,) = feeder.feed_once().fed
    _job(queue, fed.ticket_id)
    feeder.feed_once()
    assert rows(tmp_path / "orch.db")["1"]["state"] == "done"
    return feeder, github, ref(int(fed.ticket_id))


def test_a_closed_pr_labelled_abandoned_retires_its_row(tmp_path: Path) -> None:
    feeder, github, pull = _done_row(tmp_path)
    github.statuses = {pull: replace(CLOSED_PULL, abandoned=True)}

    feeder.feed_once()

    assert rows(tmp_path / "orch.db")["1"]["state"] == "abandoned"
    assert "#1 fed, job queued" not in _status(tmp_path)


def test_a_row_released_on_an_earlier_poll_is_retired_when_its_pr_is_labelled(tmp_path: Path) -> None:
    feeder, github, pull = _done_row(tmp_path)
    github.statuses = {pull: CLOSED_PULL}
    feeder.feed_once()
    assert (rows(tmp_path / "orch.db")["1"]["state"], rows(tmp_path / "orch.db")["1"]["released"]) == ("done", 1)
    github.statuses = {pull: LABELLED}

    feeder.feed_once()

    assert rows(tmp_path / "orch.db")["1"]["state"] == "abandoned"


@pytest.mark.parametrize("workflow", ["merged", "done"])
def test_a_released_row_of_a_finished_ticket_is_retired_when_its_pr_is_labelled(
    tmp_path: Path, workflow: str
) -> None:
    feeder, github, pull = _done_row(tmp_path)
    github.statuses = {pull: MERGED}
    feeder.feed_once()
    _state(tmp_path, int(pull.key), workflow)
    github.statuses = {pull: replace(MERGED, abandoned=True)}

    feeder.feed_once()
    feeder.feed_once()

    assert rows(tmp_path / "orch.db")["1"]["state"] == "abandoned"
    assert "#1 fed, job queued" not in _status(tmp_path)


def test_a_labelled_retirement_lost_to_a_lock_lands_on_the_next_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feeder, github, pull = _done_row(tmp_path)
    github.statuses = {pull: LABELLED}
    armed: list[bool] = []
    read = github.ref_statuses

    def reading(refs):
        if not armed:
            armed.append(True)
        return read(refs)

    def locked(connect, work, **kwargs):
        if armed == [True]:
            armed.append(False)
            return False
        return bookkeeping_write(connect, work, **kwargs)

    monkeypatch.setattr(github, "ref_statuses", reading)
    monkeypatch.setattr(feeder_module, "bookkeeping_write", locked)
    feeder.feed_once()
    assert rows(tmp_path / "orch.db")["1"]["state"] == "done"

    feeder.feed_once()

    assert rows(tmp_path / "orch.db")["1"]["state"] == "abandoned"


def closed_issue_wakes(tmp_path: Path) -> list[tuple[str, str, str, dict]]:
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        return [
            (recipient, action, ticket, json.loads(detail))
            for recipient, action, ticket, detail in connection.execute(
                "SELECT recipient, action, ticket_id, detail FROM jobs "
                "WHERE source_comment_id LIKE 'feeder-closed-issue:%'"
            )
        ]


def _close_source(github, reason: str | None, status: RefStatus = NOT_PLANNED) -> None:
    github.issues[HOME] = [item for item in github.issues[HOME] if item.key != "1"]
    github.filed[(HOME, 1)] = {"body": "Touches: lib/x.py", "state": "closed", "reason": reason, "labels": ()}
    github.statuses[ref(1)] = status


@pytest.mark.parametrize("done", [True, False], ids=["done", "fed"])
@pytest.mark.parametrize(
    ("reason", "status"),
    [("not_planned", NOT_PLANNED), ("duplicate", NOT_PLANNED), ("completed", COMPLETED), (None, COMPLETED)],
)
def test_a_fed_issue_closed_while_its_pr_is_open_frees_its_paths_once(
    tmp_path: Path, reason: str | None, status: RefStatus, done: bool
) -> None:
    feeder, _, github = _fed_holder(tmp_path, done=done)
    listed = github.issues[HOME][0]
    _close_source(github, reason, status)
    calls = len(github.calls)

    assert [item.ticket_id for item in feeder.feed_once().fed] == ["502"]

    marker = source_issue_closed_reason(1, 501, reason)
    retired = ("abandoned", 1, marker)
    row = rows(tmp_path / "orch.db")["1"]
    assert (row["state"], row["released"], row["waiting_reason"]) == retired

    feeder.feed_once()
    github.issues[HOME].append(listed)
    github.statuses[ref(1)] = RefStatus(Progress.OPEN)
    github.issues[HOME].append(issue(3, created_at=3.0, body="Touches: lib/x.py"))
    assert feeder.feed_once().fed == ()

    found = rows(tmp_path / "orch.db")
    assert (found["1"]["state"], found["1"]["released"], found["1"]["waiting_reason"]) == retired
    assert "#2" in found["3"]["waiting_reason"] and "#1" not in found["3"]["waiting_reason"]
    ((recipient, action, ticket, detail),) = closed_issue_wakes(tmp_path)
    assert (recipient, action, ticket) == ("grok", "blocked", "501")
    assert marker in detail["detail"]
    assert (detail["ticket_url"], detail["link"]) == (
        f"https://github.com/{HOME}/issues/1", f"https://github.com/{HOME}/pull/501",
    )
    assert [call for call in github.calls[calls:] if call.startswith("close:")] == []


def test_an_issue_closed_before_the_first_poll_is_still_released(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, box=3)
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk,"
            " issue_created_at, branch, pr_number, ticket_id, first_seen_at, seen_at, fed_at,"
            " touches, released) VALUES (?, '1', 'github', 't', 'claude', 'done', 'high', 1,"
            " 'factory/issue-1', '501', '501', 1, 1, 1, '[\"lib/x.py\"]', 0)",
            (HOME,),
        )
    github.pulls[(HOME, 501)] = {"head": "factory/issue-1", "base": "main"}
    github._next_pr = 501
    github.statuses = {ref(501): OPEN_PULL}
    github.issues[HOME] = [issue(2, created_at=2.0, body="Touches: lib/x.py")]
    _close_source(github, "not_planned")

    assert [item.ticket_id for item in feeder.feed_once().fed] == ["502"]

    row = rows(tmp_path / "orch.db")["1"]
    assert (row["state"], row["released"]) == ("abandoned", 1)
    assert len(closed_issue_wakes(tmp_path)) == 1


@pytest.mark.parametrize(
    "unconfirmed",
    [
        lambda github: github.filed.pop((HOME, 1)),
        lambda github: github.filed[(HOME, 1)].update(state="open"),
        lambda github: github.filed[(HOME, 1)].update(reason="completed") or github.fail.update(split_children=1),
        lambda github: github.statuses.update({ref(1): RefStatus(Progress.MISSING)}),
        lambda github: github.fail.update(statuses=1),
        lambda github: github.fail.update(pull_state=1),
        lambda github: github.pulls[(HOME, 501)].update(merged=True),
        lambda github: github.pulls[(HOME, 501)].update(state="closed"),
        lambda github: github.fail.update({f"intake:{HOME}": 1}),
    ],
    ids=["issue-unreadable", "issue-open", "split-unreadable", "issue-missing", "statuses-unreadable",
         "pr-unreadable", "pr-merged", "pr-closed", "intake-unreadable"],
)
def test_an_unconfirmed_closed_issue_keeps_its_hold(tmp_path: Path, unconfirmed) -> None:
    feeder, _, github = _fed_holder(tmp_path)
    _close_source(github, "not_planned")
    unconfirmed(github)

    assert feeder.feed_once().fed == ()

    found = rows(tmp_path / "orch.db")
    assert (found["1"]["state"], found["1"]["released"]) == ("done", 0)
    assert found["2"]["state"] == "waiting-blocked"
    assert closed_issue_wakes(tmp_path) == []


def _defer_first_end_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    locked = [True]

    def write(connect, work, *, site, **kwargs):
        if site == "_end_holds" and locked:
            locked.clear()
            return False
        return bookkeeping_write(connect, work, site=site, **kwargs)

    monkeypatch.setattr(feeder_module, "bookkeeping_write", write)


def test_a_closed_issue_retirement_lost_to_a_lock_wakes_once_on_the_next_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feeder, _, github = _fed_holder(tmp_path)
    _close_source(github, "not_planned")
    _defer_first_end_holds(monkeypatch)

    assert feeder.feed_once().fed == ()

    found = rows(tmp_path / "orch.db")
    assert (found["1"]["state"], found["1"]["released"]) == ("done", 0)
    assert found["2"]["state"] == "waiting-blocked"
    assert closed_issue_wakes(tmp_path) == []

    assert [item.ticket_id for item in feeder.feed_once().fed] == ["502"]

    assert rows(tmp_path / "orch.db")["1"]["state"] == "abandoned"
    assert len(closed_issue_wakes(tmp_path)) == 1


def test_an_issue_reopened_after_its_retirement_was_lost_to_a_lock_is_the_only_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feeder, _, github = _fed_holder(tmp_path)
    listed = github.issues[HOME][0]
    _close_source(github, "not_planned")
    _defer_first_end_holds(monkeypatch)
    feeder.feed_once()
    github.issues[HOME].append(listed)
    github.filed[(HOME, 1)].update(state="open", reason=None)
    github.statuses[ref(1)] = RefStatus(Progress.OPEN)

    assert feeder.feed_once().fed == ()

    found = rows(tmp_path / "orch.db")
    assert (found["1"]["state"], found["1"]["released"]) == ("done", 0)
    assert found["2"]["state"] == "waiting-blocked"
    assert closed_issue_wakes(tmp_path) == []


class PullWrites(FakeReviewActions):
    def __init__(self) -> None:
        super().__init__()
        self.closes: list[str] = []
        self.labels: list[tuple[str, str]] = []

    def set_state(self, ticket, state: str) -> None:
        super().set_state(ticket, state)
        self.labels.append((ticket.ticket_id, state))

    def close_pull(self, ticket, *args, **kwargs) -> None:
        self.closes.append(ticket.ticket_id)


def _track(tmp_path: Path, number: int, workflow: str) -> None:
    _state(tmp_path, number, workflow)
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        connection.execute(
            "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, 'github', 1)",
            (HOME, str(number)),
        )


def _ticket(tmp_path: Path, number: int) -> dict:
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        connection.row_factory = sqlite3.Row
        return dict(connection.execute(
            "SELECT * FROM ticket_state WHERE ticket_id = ?", (str(number),)
        ).fetchone())


def _abandoned_by(tmp_path: Path, number: int) -> list[str]:
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        return [source for (source,) in connection.execute(
            "SELECT source FROM ticket_transitions WHERE ticket_id = ? AND to_state = 'abandoned'",
            (str(number),),
        )]


def _assert_only_labelled(actions: PullWrites, github, number: int) -> None:
    assert [state for ticket, state in actions.labels if ticket == str(number)] == ["abandoned"]
    assert (actions.closes, actions.merges, actions.approvals, actions.handoffs) == ([], [], [], [])
    assert github.pull_state(HOME, number) == "open"
    assert [call for call in github.calls if call.startswith("close:")] == []


@pytest.mark.parametrize("reason", ["not_planned", "duplicate"])
def test_a_closed_source_issue_abandons_its_open_pr_ticket(tmp_path: Path, reason: str) -> None:
    feeder, queue, github = _fed_holder(tmp_path)
    _track(tmp_path, 501, "review")
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    actions = dispatcher.review_actions = PullWrites()
    source = FeederSource(github)
    _close_source(github, reason)

    dispatcher.poll_once(source)

    found = rows(tmp_path / "orch.db")
    assert (found["1"]["state"], found["1"]["released"], found["2"]["state"]) == ("abandoned", 1, "fed")
    assert [job.request.ticket_id for job in dispatcher.grok_delivery.jobs] == ["501"]
    assert _ticket(tmp_path, 501)["workflow_state"] == "abandoned"

    for _ in range(3):
        dispatcher.poll_once(source)

    assert _ticket(tmp_path, 501)["workflow_state"] == "abandoned"
    assert _abandoned_by(tmp_path, 501) == ["closed-unmerged"]
    assert [job.request.ticket_id for job in dispatcher.grok_delivery.jobs] == ["501"]
    assert len(closed_issue_wakes(tmp_path)) == 1
    with queue.connect() as connection:
        assert [row["state"] for row in connection.execute(
            "SELECT state FROM jobs WHERE ticket_id = '501' AND recipient != 'grok'"
        )] == ["cancelled"]
    _assert_only_labelled(actions, github, 501)


def test_an_existing_closed_source_issue_abandons_its_waiting_max_ticket(tmp_path: Path) -> None:
    feeder, queue, github = _fed_holder(tmp_path)
    _close_source(github, "not_planned")
    feeder.feed_once()
    _track(tmp_path, 501, "waiting-max")
    with queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'done' WHERE recipient = 'grok'")
        connection.execute(
            "UPDATE ticket_state SET stuck = 1, stuck_reason = 'x', paused_action = 'build',"
            " paused_recipient = 'claude' WHERE ticket_id = '501'"
        )
        connection.execute("INSERT INTO ticket_reads (repo, ticket_id, read_at) VALUES (?, '501', 1)", (HOME,))
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    actions = dispatcher.review_actions = PullWrites()

    dispatcher.poll_once(FeederSource(github))

    ticket = _ticket(tmp_path, 501)
    assert ticket["workflow_state"] == "abandoned"
    assert {name: ticket[name] for name in SETTLE_CLEARS} == SETTLE_CLEARS
    assert dispatcher.grok_delivery.jobs == []
    _assert_only_labelled(actions, github, 501)


def _approved_board(tmp_path: Path):
    """PR 501 of #1 approved in the merge queue, its mergeability unread, on the feeder's database."""
    (tmp_path / "orch.db").symlink_to(tmp_path / "d.db")
    board = Board(tmp_path)
    feeder, _, github, _ = make_feeder(tmp_path, now=board.now)
    github.issues[HOME] = [issue(1, created_at=1.0, body="Touches: lib/x.py")]
    github.statuses = {ref(501): OPEN_PULL}
    assert [fed.ticket_id for fed in feeder.feed_once().fed] == ["501"]
    pr = board.open("501", sha(1), repo=HOME)
    board.build_and_approve(pr, mergeable=None)
    assert board.state("501", HOME)["workflow_state"] == "merge-queue"
    board.dispatcher.feeder = feeder
    return board, pr, github


def _mergeable(pr) -> None:
    pr.mergeable, pr.mergeable_state = True, "clean"


def _closure_wakes(board: Board) -> list[str]:
    return [job.request.ticket_id for job in board.grok.jobs
            if job.request.source_comment_id.startswith("feeder-closed-issue:")]


@pytest.mark.parametrize("reason", ["not_planned", "duplicate"])
def test_an_approved_pr_does_not_merge_in_the_poll_that_reads_its_source_closed(
    tmp_path: Path, reason: str
) -> None:
    board, pr, github = _approved_board(tmp_path)
    _close_source(github, reason)
    _mergeable(pr)

    for _ in range(3):
        board.poll()
        assert board.actions.merges == []
        assert board.state("501", HOME)["workflow_state"] == "abandoned"
        assert _closure_wakes(board) == ["501"]

    assert (pr.merged, pr.closed, board.actions.pull_events) == (False, False, [])


def test_an_approved_pr_whose_source_stays_open_still_merges(tmp_path: Path) -> None:
    board, pr, _ = _approved_board(tmp_path)
    _mergeable(pr)

    board.poll()

    assert board.actions.merges == [(True, sha(1))]
    assert closed_issue_wakes(tmp_path) == []


def test_a_closed_source_stops_the_merge_while_the_factorys_own_close_settles(tmp_path: Path) -> None:
    board, pr, github = _approved_board(tmp_path)
    _close_source(github, "not_planned")
    board.dispatcher.feeder.feed_once()
    with board.queue.connect() as connection:
        record_own_close(connection, board.snapshot(pr), pr.head, "reopened", board.now[0])
    _mergeable(pr)

    board.poll()

    assert board.actions.merges == []
    assert board.state("501", HOME)["workflow_state"] == "merge-queue"

    board.now[0] += 60
    board.poll()

    assert board.actions.merges == []
    assert board.state("501", HOME)["workflow_state"] == "abandoned"


@pytest.mark.parametrize("pull_status", [OPEN_PULL, CLOSED_PULL], ids=["open", "cached-closed"])
@pytest.mark.parametrize("reason", ["not_planned", "duplicate"])
def test_a_source_closed_just_after_the_factorys_own_reopen_never_merges(
    tmp_path: Path, reason: str, pull_status: RefStatus
) -> None:
    board, pr, github = _approved_board(tmp_path)
    reopened_at = board.now[0]
    with board.queue.connect() as connection:
        record_own_close(connection, board.snapshot(pr), pr.head, "reopened", reopened_at)
    _close_source(github, reason)
    github.statuses[ref(501)] = pull_status
    _mergeable(pr)

    for elapsed, workflow in ((28, "merge-queue"), (58, "merge-queue"), (60, "abandoned"), (90, "abandoned")):
        board.now[0] = reopened_at + elapsed
        board.poll()
        assert board.actions.merges == []
        assert board.state("501", HOME)["workflow_state"] == workflow
        assert rows(tmp_path / "orch.db")["1"]["released"] == 1
        assert _closure_wakes(board) == ["501"]

    assert (pr.merged, pr.closed) == (False, False)


def test_an_approved_pr_whose_source_stays_open_merges_just_after_the_factorys_own_reopen(
    tmp_path: Path,
) -> None:
    board, pr, _ = _approved_board(tmp_path)
    with board.queue.connect() as connection:
        record_own_close(connection, board.snapshot(pr), pr.head, "reopened", board.now[0])
    _mergeable(pr)
    board.now[0] += 29

    board.poll()

    assert board.actions.merges == [(True, sha(1))]


def _fail_next(github, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    if failure == "locked":
        _defer_first_end_holds(monkeypatch)
    elif failure == "issue_record":
        read = github.issue_record

        def unreadable(repo: str, number: int):
            monkeypatch.setattr(github, "issue_record", read)
            raise RuntimeError("issue unreadable")

        monkeypatch.setattr(github, "issue_record", unreadable)
    else:
        github.fail.update({failure: 1})


MISSING = RefStatus(Progress.MISSING)


@pytest.mark.parametrize("reread", [
    None, {501: MISSING}, {1: MISSING}, {1: MISSING, 501: MISSING}, {501: CLOSED_PULL},
], ids=["unread", "pull-missing", "issue-missing", "both-missing", "pull-cached-closed"])
@pytest.mark.parametrize("failure", ["issue_record", "pull_state", "split_children", "locked"])
def test_a_closure_the_feeder_could_not_settle_stops_the_merge_until_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, reread: dict[int, RefStatus] | None
) -> None:
    board, pr, github = _approved_board(tmp_path)
    _close_source(github, "completed", COMPLETED)
    _fail_next(github, monkeypatch, failure)
    _mergeable(pr)

    board.poll()

    assert rows(tmp_path / "orch.db")["1"]["released"] == 0
    assert (board.actions.merges, _closure_wakes(board)) == ([], [])

    complete = dict(github.statuses)
    if reread is None:
        github.fail.update(statuses=1)
    else:
        github.statuses.update({ref(number): status for number, status in reread.items()})
    board.poll()

    assert rows(tmp_path / "orch.db")["1"]["released"] == int(github.statuses[ref(501)] == CLOSED_PULL)
    assert board.actions.merges == []

    github.statuses = complete
    board.poll()

    assert board.actions.merges == []
    assert board.state("501", HOME)["workflow_state"] == "abandoned"
    assert _closure_wakes(board) == ["501"]


@pytest.mark.parametrize("pull_status", [MISSING, CLOSED_PULL], ids=["missing", "cached-closed"])
def test_a_closure_first_read_without_an_open_pr_status_stops_the_merge(
    tmp_path: Path, pull_status: RefStatus
) -> None:
    board, pr, github = _approved_board(tmp_path)
    _close_source(github, "not_planned")
    github.statuses[ref(501)] = pull_status
    _mergeable(pr)

    board.poll()

    assert (board.actions.merges, _closure_wakes(board)) == ([], [])

    github.statuses[ref(501)] = OPEN_PULL
    board.poll()

    assert board.actions.merges == []
    assert board.state("501", HOME)["workflow_state"] == "abandoned"
    assert _closure_wakes(board) == ["501"]


def test_a_cached_open_status_does_not_settle_a_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board, pr, github = _approved_board(tmp_path)
    _close_source(github, "not_planned")
    _fail_next(github, monkeypatch, "locked")
    _mergeable(pr)
    board.poll()

    github.statuses[ref(1)] = RefStatus(Progress.OPEN)
    board.poll()

    assert board.actions.merges == []
    assert board.state("501", HOME)["workflow_state"] == "abandoned"
    assert _closure_wakes(board) == ["501"]


def test_a_closed_pr_does_not_settle_a_closure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    board, pr, github = _approved_board(tmp_path)
    _close_source(github, "not_planned")
    complete = dict(github.statuses)
    with monkeypatch.context() as patch:
        patch.setattr(github, "pull_state", lambda repo, number: "closed")
        board.poll()

    github.statuses[ref(1)] = MISSING
    _mergeable(pr)
    board.poll()

    assert board.actions.merges == []

    github.statuses = complete
    board.poll()

    assert board.actions.merges == []
    assert board.state("501", HOME)["workflow_state"] == "abandoned"
    assert _closure_wakes(board) == ["501"]


def test_a_retirement_that_raises_leaves_the_closure_unsettled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board, pr, github = _approved_board(tmp_path)
    _close_source(github, "not_planned")
    _mergeable(pr)

    def broken(*args) -> bool:
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(board.dispatcher.feeder, "_end_holds", broken)
        board.poll()

    assert board.actions.merges == []

    board.poll()

    assert board.actions.merges == []
    assert board.state("501", HOME)["workflow_state"] == "abandoned"


@pytest.mark.parametrize("pull_status", [OPEN_PULL, MISSING], ids=["pull-open", "pull-missing"])
@pytest.mark.parametrize("listed", [True, False])
def test_an_unsettled_closure_whose_issue_is_open_again_merges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listed: bool, pull_status: RefStatus
) -> None:
    board, pr, github = _approved_board(tmp_path)
    source = github.issues[HOME][0]
    _close_source(github, "not_planned")
    _fail_next(github, monkeypatch, "pull_state")
    _mergeable(pr)
    board.poll()
    assert board.actions.merges == []

    github.filed[(HOME, 1)].update(state="open", reason=None)
    github.statuses.update({ref(1): RefStatus(Progress.OPEN), ref(501): pull_status})
    if listed:
        github.issues[HOME].append(source)
    board.poll()

    assert board.actions.merges == [(True, sha(1))]
    assert closed_issue_wakes(tmp_path) == []


@pytest.mark.parametrize("timed_out", [False, True], ids=["outage", "timed-out"])
def test_the_closure_wake_outlives_a_delivery_outage_on_the_abandoned_ticket(
    tmp_path: Path, timed_out: bool
) -> None:
    board, pr, github = _approved_board(tmp_path)
    board.dispatcher.grok_delivery = RaisingGrokDelivery(RuntimeError("delivery outage"))
    _close_source(github, "not_planned")
    _mergeable(pr)
    board.poll()
    assert board.state("501", HOME)["workflow_state"] == "abandoned"
    if timed_out:
        (wake,) = [job for job in board.queue.outstanding() if job.request.action == "blocked"]
        board.now[0] += wake.request.timeout_seconds
        board.poll()

    board.grok = board.dispatcher.grok_delivery = FakeGrokDelivery()
    for _ in range(3):
        board.poll()

    assert _closure_wakes(board) == ["501"]
    assert board.state("501", HOME)["workflow_state"] == "abandoned"
    assert board.actions.merges == []
