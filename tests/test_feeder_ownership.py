"""The feeder on a shared repo: a ticket is claimed first, and one that is somebody else's is held."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from lib import attention, ownership
from lib.feeder import IntakeIssue
from lib.ownership import Marker, Owned, marker_line, markers, released_line
from lib.write_gate import WriteGate, WriteScope
from tests.test_feeder import (
    BASE_SHA,
    GITHUB_ORCH,
    LINEAR_FACTORY_MD,
    LINEAR_ORCH,
    FakeGitHub,
    FakeLinear,
    issue,
    linear_issue,
    make_feeder,
)
from tests.test_intake_assignees import OURS as OUR_USER
from tests.test_write_gate import SHARED_ORCH

SHARED_LINEAR_ORCH = "factory_owner: alice\n" + LINEAR_ORCH.replace(
    "    factory_ref: dev\n", "    factory_ref: dev\n    shared_repo: true\n"
) + f"      linear_assignees: {{proj-1: [{OUR_USER}]}}\n"
BY_HAND = "c" * 40


class GitHub(FakeGitHub):
    """Pull requests have authors, and `before` runs ahead of each write that starts a ticket."""

    def __init__(self) -> None:
        super().__init__()
        self.before: Callable[[str], None] = lambda step: None

    def own_login(self) -> str:
        return "MaxHarris1"

    def pull_owner_facts(self, repo: str, number: int) -> tuple[str, str]:
        pull = self.pulls[(repo, number)]
        return pull.get("author", "maxharris1"), pull["body"]

    def create_start_commit(self, repo: str, base_sha: str, message: str) -> str:
        self.before("commit")
        return super().create_start_commit(repo, base_sha, message)

    def create_branch(self, repo: str, branch: str, sha: str) -> None:
        self.before("branch")
        if (repo, branch) in self.branches:
            raise RuntimeError("Reference already exists")
        super().create_branch(repo, branch, sha)

    def open_draft_pull(self, repo: str, **values: str) -> int:
        self.before("pull")
        return super().open_draft_pull(repo, **values)


class Board:
    """One ticket in intake, assigned to this Factory's person."""

    def __init__(self, tmp_path: Path, tracker: str, *, shared: bool = True):
        self.github, self.linear, self.now = GitHub(), FakeLinear(), [10_000.0]
        if tracker == "linear":
            self.ticket = replace(linear_issue(), linear_project="proj-1", assignee=OUR_USER)
            orch, text = SHARED_LINEAR_ORCH if shared else LINEAR_ORCH, {"factory_text": LINEAR_FACTORY_MD}
        else:
            self.ticket = replace(issue(7), assignees=("maxharris1",))
            orch, text = SHARED_ORCH if shared else GITHUB_ORCH, {}
        self.repo, self.key = self.ticket.repo, self.ticket.key
        self.branch = self.ticket.branch or ("factory/alice/issue-7" if shared else "factory/issue-7")
        self.feeder, self.queue, *_ = make_feeder(
            tmp_path, orch=orch, github=self.github, linear=self.linear, now=self.now, **text)
        with self.queue.connect() as connection:
            attention.ensure_table(connection)
            if shared:  # as the poll does before it feeds
                ownership.bind(connection, "alice", 1.0)
                ownership.activate(connection, "alice", {self.repo: tracker}, 1.0)
        self.intake(self.ticket)

    def intake(self, *issues: IntakeIssue) -> None:
        if self.ticket.tracker == "linear":
            self.linear.issues = list(issues)
        else:
            self.github.issues[self.repo] = list(issues)

    def feed(self) -> list[str]:
        self.now[0] += 60
        return [ref.ticket_id for ref in self.feeder.feed_once().fed]

    def row(self) -> Owned | None:
        with self.queue.connect() as connection:
            return ownership.by_issue(connection, self.repo, self.key)

    def put(self, state: str = "owned", **values: object) -> None:
        with self.queue.connect() as connection:
            ownership.put(connection, self.repo, self.key, **{  # type: ignore[arg-type]
                "slug": "alice", "state": state, "source": "feeder", "now": 1.0, "branch": self.branch, **values})

    def told(self) -> list[tuple[str, str, float]]:
        with sqlite3.connect(self.queue.path) as connection:
            return connection.execute(
                "SELECT ticket_id, detail, raised_at FROM needs_attention WHERE reason = ?",
                (attention.TICKET_NOT_OURS,)).fetchall()

    def pull(self, body: str = "By hand", *, author: str = "bob", number: int = 40) -> int:
        self.github.branches[(self.repo, self.branch)] = BY_HAND
        self.github.pulls[(self.repo, number)] = {
            "head": self.branch, "base": "main", "body": body, "author": author}
        return number

    def commented(self) -> int:
        return sum(map(len, (*self.github.posted.values(), *self.linear.posted.values())))


@pytest.fixture(params=["github", "linear"])
def board(tmp_path: Path, request: pytest.FixtureRequest) -> Board:
    return Board(tmp_path, request.param)


def test_a_ticket_is_claimed_before_the_first_write_about_it(board: Board) -> None:
    seen: dict[str, Owned | None] = {}
    board.github.before = lambda step: seen.setdefault(step, board.row())
    fed = board.feed()
    assert list(seen) == ["commit", "branch", "pull"]
    for row in seen.values():
        assert row is not None and (row.state, row.source, row.branch) == ("owned", "feeder", board.branch)
    assert seen["commit"].start_sha is None and seen["branch"].start_sha == board.github.branches[
        (board.repo, board.branch)]
    row = board.row()
    assert row is not None and (row.pr_number, [row.ticket_id]) == ("501", fed)
    assert row.linear_id == board.ticket.linear_id
    pull = board.github.pulls[(board.repo, 501)]
    assert pull["head"] == board.branch and markers(pull["body"]) == {Marker("alice")}
    assert board.told() == []


def test_a_marker_in_the_tickets_text_is_not_the_pull_requests(board: Board) -> None:
    text = f"{marker_line('bob')}\n"
    board.intake(replace(board.ticket, title=f"Say hello {marker_line('bob')}", body=text + board.ticket.body))
    assert len(board.feed()) == 1
    assert markers(board.github.pulls[(board.repo, 501)]["body"]) == {Marker("alice")}


@pytest.mark.parametrize(
    ("body", "author", "reason"),
    [
        (None, "", "exists and this Factory did not make it"),
        ("By hand", "bob", "was not opened by this Factory"),
        ("By hand", "maxharris1", "was not opened by this Factory"),
        (marker_line("alice"), "maxharris1", "was not opened by this Factory"),
        (marker_line("bob"), "bob", "belongs to bob's Factory"),
        (released_line("bob"), "bob", "was let go by bob"),
    ],
)
def test_work_found_on_the_branch_is_held_and_told_once(
    board: Board, body: str | None, author: str, reason: str
) -> None:
    if body is None:
        board.github.branches[(board.repo, board.branch)] = BY_HAND
    else:
        board.pull(body, author=author)
    before = dict(board.github.pulls), dict(board.github.branches)
    assert [board.feed() for _ in range(3)] == [[], [], []]
    ((name, detail, raised),) = board.told()
    assert (name, raised) == (board.key, 10_060.0)
    assert reason in detail and f"orch ownership takeover {board.repo} {board.key}" in detail
    assert board.row() is None, "a ticket that is not ours is not recorded"
    assert (board.github.pulls, board.github.branches) == before
    assert board.github.commits == [] and board.github.labels == {} and board.commented() == 0


@pytest.mark.parametrize("ending", ["out-of-intake", "branch-gone", "taken-over"])
def test_the_attention_item_clears(board: Board, ending: str) -> None:
    number = board.pull()
    board.feed()
    assert len(board.told()) == 1
    if ending == "out-of-intake":
        board.intake()
    elif ending == "branch-gone":
        board.github.pulls.clear()
        board.github.branches.clear()
    else:
        board.put(source="takeover", pr_number=str(number), ticket_id=board.key)
        board.github.pulls[(board.repo, number)]["body"] = marker_line("alice")
    fed = board.feed()
    assert board.told() == []
    assert len(fed) == (ending != "out-of-intake")
    if ending == "taken-over":
        assert list(board.github.pulls) == [(board.repo, number)] and board.github.commits == []


@pytest.mark.parametrize(
    ("body", "reason"),
    [(marker_line("bob"), "belongs to bob's Factory"), (released_line("bob"), "was let go by bob"),
     ("By hand", "was not opened by this Factory")],
)
def test_another_branchs_pull_request_for_the_ticket_holds_it(board: Board, body: str, reason: str) -> None:
    ours = board.branch
    board.branch = "factory/bob/issue-7" if board.key == "7" else f"bob/{board.key.lower()}-an-older-title"
    board.pull(body)
    assert [board.feed() for _ in range(2)] == [[], []]
    ((name, detail, _),) = board.told()
    assert name == board.key and reason in detail and "orch ownership takeover" in detail
    assert (board.repo, ours) not in board.github.branches and board.row() is None
    board.github.pulls.clear()
    assert len(board.feed()) == 1 and board.told() == []


def test_a_branch_that_only_mentions_the_ticket_is_another_tickets(tmp_path: Path) -> None:
    board = Board(tmp_path, "linear")
    branch = f"x-999-follow-up-to-{board.key.lower()}"
    board.github.branches[(board.repo, branch)] = BY_HAND
    board.github.pulls[(board.repo, 40)] = {"head": branch, "base": "main", "body": ownership.marker_line("alice")}
    board.put()
    board.github.branches.pop((board.repo, board.branch), None)
    assert board.feed() == [board.key] and board.told() == []
    row = board.row()
    assert row is not None and row.pr_number != "40"


def test_a_takeover_without_the_pull_request_that_names_it_begins_a_new_one(tmp_path: Path) -> None:
    board = Board(tmp_path, "linear")
    branch = f"bob/unblocks-{board.key.lower()}"
    board.github.branches[(board.repo, branch)] = BY_HAND
    board.github.pulls[(board.repo, 40)] = {"head": branch, "base": "main", "body": "By hand", "author": "bob"}
    assert board.feed() == [] and len(board.told()) == 1
    board.put(source="takeover")
    pull = board.github.pulls[(board.repo, 40)]
    pull["body"] = ownership.marker_line("bob")
    assert board.feed() == [] and "belongs to bob's Factory" in board.told()[0][1], "a Factory's is never passed over"
    pull["body"] = "By hand"
    board.put(source="takeover")
    assert board.feed() == [board.key] and board.told() == []


def test_a_pull_request_opened_after_a_takeover_without_one_is_left_alone(board: Board) -> None:
    board.github.branches[(board.repo, board.branch)] = "d" * 40
    board.put(source="takeover", start_sha="d" * 40)
    board.pull("Mine", author="carol")
    assert board.feed() == [] and board.github.pulls[(board.repo, 40)]["body"] == "Mine"
    ((_, detail, _),) = board.told()
    assert "PR #40" in detail


def test_a_takeover_that_did_not_finish_is_told(board: Board) -> None:
    board.put(source="takeover", note=ownership.TAKING)
    assert board.feed() == [] and board.github.commits == []
    ((_, detail, _),) = board.told()
    assert "takeover did not finish" in detail


def test_a_ticket_let_go_that_the_poll_had_started_is_told(board: Board) -> None:
    fed = board.feed()
    with board.queue.connect() as connection:
        row = ownership.by_issue(connection, board.repo, board.key)
        assert row is not None
        ownership.update(connection, row, 2.0, state="released")
        connection.execute("CREATE TABLE IF NOT EXISTS ticket_state (repo TEXT, ticket_id TEXT, workflow_state TEXT)")
        connection.execute("INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, ?, 'building')",
                           (board.repo, fed[0]))
    assert [board.feed() for _ in range(2)] == [[], []]
    ((name, detail, raised),) = board.told()
    assert (name, raised) == (board.key, 10_120.0) and "this Factory let it go" in detail


def test_a_branch_somebody_else_made_first_is_left_to_them(board: Board) -> None:
    def race(step: str) -> None:
        if step == "branch":
            board.github.branches[(board.repo, board.branch)] = BY_HAND

    board.github.before = race
    assert board.feed() == [] and board.feed() == []
    assert board.row() is None and board.github.pulls == {}
    assert board.github.branches == {(board.repo, board.branch): BY_HAND}
    ((_, detail, raised),) = board.told()
    assert raised == 10_060.0 and "orch ownership takeover" in detail


@pytest.mark.parametrize("step", ["commit", "branch", "pull"])
def test_a_feed_that_stopped_part_way_goes_on_from_its_own_branch(board: Board, step: str) -> None:
    stopped: list[str] = []

    def stop(at: str) -> None:
        if at == step and not stopped:
            stopped.append(at)
            raise RuntimeError("stopped")

    board.github.before = stop
    assert board.feed() == []
    row = board.row()
    assert row is not None and row.active and row.pr_number is None
    assert len(board.feed()) == 1
    assert len(board.github.branches) == len(board.github.pulls) == 1
    assert len(board.github.commits) == (2 if step == "branch" else 1)
    assert board.told() == []


def test_a_branch_whose_creation_was_not_confirmed_is_ours(board: Board) -> None:
    create = board.github.create_branch

    def unconfirmed(*args: str) -> None:
        create(*args)
        raise RuntimeError("timed out")

    board.github.create_branch = unconfirmed  # type: ignore[method-assign]
    assert len(board.feed()) == 1
    assert len(board.github.branches) == 1 and board.told() == []


def test_a_claimed_branch_that_moved_on_is_somebody_elses(board: Board) -> None:
    board.github.branches[(board.repo, board.branch)] = BY_HAND
    board.put(start_sha="d" * 40)
    assert board.feed() == [] and len(board.told()) == 1 and board.github.pulls == {}


def test_our_marked_pull_request_that_was_not_recorded_is_found_again(board: Board) -> None:
    opened = board.github.open_draft_pull

    def unconfirmed(*args: str, **values: str) -> int:
        opened(*args, **values)
        board.github.open_draft_pull = opened  # type: ignore[method-assign]
        raise RuntimeError("timed out")

    board.github.open_draft_pull = unconfirmed  # type: ignore[method-assign]
    assert board.feed() == []
    assert len(board.feed()) == 1
    row = board.row()
    assert row is not None and row.pr_number == "501"
    assert row.ticket_id == (board.key if board.ticket.tracker == "linear" else "501")
    assert list(board.github.pulls) == [(board.repo, 501)] and board.told() == []


@pytest.mark.parametrize("state", ["handing-off", "released"])
def test_a_ticket_this_factory_let_go_is_not_taken_again(board: Board, state: str) -> None:
    board.put(state, pr_number="501")
    assert board.feed() == []
    row = board.row()
    assert row is not None and row.state == state
    ((_, detail, _),) = board.told()
    assert "this Factory let it go" in detail and board.github.commits == []


def test_a_ticket_let_go_before_any_work_can_be_taken_again(board: Board) -> None:
    board.put("released")
    assert len(board.feed()) == 1
    row = board.row()
    assert row is not None and (row.state, row.pr_number) == ("owned", "501")


def test_a_database_of_another_installation_feeds_nothing(board: Board, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ownership.INSTALLATION_ENV, "elsewhere")
    assert board.feed() == [] and board.row() is None
    assert board.github.commits == [] and board.github.pulls == {}


@pytest.mark.parametrize("tracker", ["github", "linear"])
@pytest.mark.parametrize("found", [None, "branch", "pull"])
def test_a_repo_that_is_not_shared_builds_on_what_it_finds(tmp_path: Path, tracker: str, found: str | None) -> None:
    board = Board(tmp_path, tracker, shared=False)
    if found == "branch":
        board.github.branches[(board.repo, board.branch)] = BY_HAND
    elif found == "pull":
        board.pull(marker_line("bob"))
    assert len(board.feed()) == 1
    ((_, number),) = board.github.pulls
    assert number == (40 if found == "pull" else 501)
    assert found == "pull" or "factory-owner" not in board.github.pulls[(board.repo, number)]["body"]
    assert [base for _, base, _ in board.github.commits] == ([] if found else [BASE_SHA])
    assert board.row() is None and board.told() == []


def gate_notes(board: Board) -> None:
    """The feeder's held notes pass the real write gate, as LivePollSource's do."""
    gate, scopes = WriteGate(board.queue.connect, board.feeder.config), []

    @contextmanager
    def write_scope(repo: str, ticket_id: str | None = None, **values) -> Iterator[None]:
        scopes.append(WriteScope(repo, ticket_id, **values))
        try:
            yield
        finally:
            scopes.pop()

    post = board.github.post_issue_comment_once

    def gated(repo: str, number: int, body: str, marker: str) -> str:
        gate.github(["gh", "api", "-X", "POST", f"repos/{repo}/issues/{number}/comments"], scopes[-1])
        return post(repo, number, body, marker)

    board.feeder.write_scope = write_scope
    board.github.post_issue_comment_once = gated  # type: ignore[method-assign]


@pytest.mark.parametrize("lost", ["labels", "pull"], ids=["pr-recorded", "pr-found-by-branch"])
@pytest.mark.parametrize("owner", ["alice", "bob"])
def test_a_held_note_goes_only_on_a_pull_request_that_is_still_ours(tmp_path: Path, owner: str, lost: str) -> None:
    board = Board(tmp_path, "github")
    gate_notes(board)
    if lost == "labels":
        board.github.fail["labels"] = 1
    else:
        open_pull = board.github.open_draft_pull

        def interrupted(repo: str, **values: str) -> int:
            open_pull(repo, **values)
            raise RuntimeError("lost response")

        board.github.open_draft_pull = interrupted  # type: ignore[method-assign]
    assert board.feed() == []
    posted = board.commented()
    board.github.pulls[(board.repo, 501)]["body"] = marker_line(owner)
    board.feeder.config = replace(board.feeder.config, refused_harnesses=("claude",))

    for _ in range(2):
        report = board.feeder.feed_once()
        assert (report.blocked, report.errors) == (1, 0)
        assert board.commented() == posted + (owner == "alice")
