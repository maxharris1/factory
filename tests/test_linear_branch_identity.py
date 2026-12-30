import copy
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from lib import intake_pause, ownership
from lib.branch_stack import OpenPull
from lib.cloud_bundle import target_branch_from_job
from lib.feeder import FEEDER_TABLE, feeder_items
from lib.feeder.runner import validate_linear_branch
from lib.dispatch.transitions import write_workflow_state
from lib.dispatcher import Dispatcher, TicketRef
from lib.intake_live import OPEN_PULLS_TTL, LinearIntakeClient
from lib.orch_yml import LinearWebhookConfig
from lib.poll.linear import LINEAR_STATES_QUERY
from lib.poll.source import LinearBranchInvalid, LivePollSource
from lib.poll_source import HTTPResult
from lib.pr_title import SOURCES_TABLE
from lib.queue import SQLiteJobQueue
from tests import test_live_poll as live
from tests.test_feeder import headers, rows
from tests.test_feeder_ownership import Board, GitHub
from tests.test_intake_assignees import OURS as OUR_USER
from tests.test_ownership_command import Desk, opened
from tests.test_poll_graphql import _batch_gh, _graphql_calls
from tests.two_factories import REPO

NATIVE = "Max/TeamA/AUT-7-Fix-Login"


@pytest.mark.parametrize(("branch", "key"), [
    ("Max/TeamA/APP-12-Fix-Login", "APP-12"),
    ("max/aut-7-linear-work", "AUT-7"),
    ("app-12-x", "APP-12"),
    ("sam-2/app-1-x", "APP-1"),
])
def test_validate_linear_branch_accepts_native_names(branch: str, key: str) -> None:
    assert validate_linear_branch(branch, issue_key=key) is None
    assert validate_linear_branch(branch) is None


@pytest.mark.parametrize("branch", [
    None, "", 7, " Max/AUT-7", "max/aut-7 ", "max/aut 7", "max/aut-7\tx", "max/aut-7\u2003x",
    "max/aut-7..x", "refs/heads/aut-7", "max//aut-7", "max/.hidden/aut-7", "aut-7.lock",
    "max/aut-7.", "max/aut-7/", "-aut-7", "max/aut-7@{x", "aut-7-" + "a" * 195,
    "max/aut-8-x", "aut-7/aut-8-x",
])
def test_validate_linear_branch_rejects(branch: object) -> None:
    reason = validate_linear_branch(branch, issue_key="AUT-7")
    assert reason and "AUT-7" in reason and repr(branch) in reason


class Recorded:
    def __init__(self, board: Board):
        self.board = board
        self.before = self.writes()

    def writes(self) -> dict[str, Any]:
        board = self.board
        item = rows(board.queue.path).get(board.key, {})
        with sqlite3.connect(board.queue.path) as connection:
            jobs = connection.execute("SELECT action, recipient FROM jobs").fetchall()
        github = board.github
        return copy.deepcopy({
            "github": (github.commits, github.branches, github.pulls, github.labels, github.posted),
            "linear": board.linear.posted, "owned": board.row(), "jobs": jobs,
            "recorded": [item.get(name) for name in ("branch", "pr_number")],
        })

    def held(self, reason: str) -> None:
        item = rows(self.board.queue.path)[self.board.key]
        assert (item["state"], item["waiting_reason"]) == ("waiting-blocked", reason)
        assert flags(self.board) == {self.board.key: reason}
        assert self.writes() == self.before


def flags(board: Board) -> dict[str, str]:
    with sqlite3.connect(board.queue.path) as connection:
        return dict(connection.execute(
            "SELECT ticket_id, detail FROM needs_attention WHERE reason = 'linear-branch-invalid'"))


@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.parametrize("body", ["valid", "No template", "missing target"])
@pytest.mark.parametrize("change", [
    {"branch": None}, {"branch": " Max/AUT-7"}, {"branch": "Max/AUT-7..x"}, {"branch": "Max//AUT-7"},
    {"branch": "Max/AUT-8"}, {"linear_id": None}, {"linear_id": " "},
])
def test_strict_intake_holds_invalid_branch(
    tmp_path: Path, change: dict[str, str | None], body: str, shared: bool
) -> None:
    board = Board(tmp_path, "linear", shared=shared)
    text = {"valid": board.ticket.body, "missing target": board.ticket.body.replace(
        "Risk: low", "Risk: low\nTarget branch: not-there")}.get(body, body)
    board.intake(replace(board.ticket, body=text, **change))
    recorded = Recorded(board)

    assert board.feed() == []

    recorded.held(validate_linear_branch(change["branch"], issue_key=board.key) if "branch" in change
                  else "AUT-7 has no Linear issue id")
    board.intake(board.ticket)
    assert board.feed() == [board.key] and flags(board) == {}


OTHER = "max/aut-7-another-title"


def interrupted(board: Board, step: str) -> None:
    if step == "pull":
        board.github.fail["pull"] = 1
    else:
        post = board.linear.post_linear_comment

        def stop(issue_id: str, body: str) -> str:
            board.linear.post_linear_comment = post  # type: ignore[method-assign]
            raise RuntimeError("stopped")

        board.linear.post_linear_comment = stop  # type: ignore[method-assign]
    assert board.feed() == []


@pytest.mark.parametrize("case", [
    "feeder-branch", "owned-branch", "missing-id", "recorded-pull", "owned-pull", "tracked-pull",
])
def test_recovery_holds_stale_branch(tmp_path: Path, case: str) -> None:
    board = Board(tmp_path, "linear", shared=case.startswith("owned"))
    pull = None
    if case == "feeder-branch":
        interrupted(board, "pull")
        board.intake(replace(board.ticket, branch=OTHER))
        reason = f"AUT-7 gitBranchName {OTHER!r} is not its recorded feeder branch {board.branch!r}"
    elif case == "owned-branch":
        board.put(branch=OTHER)
        reason = f"AUT-7 gitBranchName {board.branch!r} is not its recorded ownership branch {OTHER!r}"
    elif case == "missing-id":
        interrupted(board, "pull")
        board.intake(replace(board.ticket, linear_id=None))
        reason = "AUT-7 has no Linear issue id"
    else:
        if case == "recorded-pull":
            interrupted(board, "brief")
            number = 501
        else:
            number = board.pull(ownership.marker_line("alice"), author="maxharris1")
        pull = board.github.pulls[(board.repo, number)]
        pull["head"] = OTHER
        if case == "owned-pull":
            board.put(pr_number=str(number))
        elif case == "tracked-pull":
            with board.queue.connect() as connection:
                connection.execute(
                    f"CREATE TABLE IF NOT EXISTS {SOURCES_TABLE}"
                    " (repo TEXT, ticket_id TEXT, source TEXT, pr_number TEXT)")
                connection.execute(
                    f"INSERT INTO {SOURCES_TABLE} (repo, ticket_id, source, pr_number) VALUES (?, ?, ?, ?)",
                    (board.repo, board.key, board.key, str(number)))
        reason = f"AUT-7 PR #{number} is not on its gitBranchName {board.branch!r}"
    recorded = Recorded(board)

    assert [board.feed(), board.feed()] == [[], []]

    recorded.held(reason)
    if pull is not None:
        pull["head"] = board.branch
    if case == "owned-branch":
        board.put()
    board.intake(board.ticket)
    assert board.feed() == [board.key] and flags(board) == {}


def test_recovery_keeps_the_hold_of_an_accepted_go(tmp_path: Path) -> None:
    board = Board(tmp_path, "linear")
    assert board.feed() == [board.key]
    with board.queue.connect() as connection:
        connection.execute(f"UPDATE {FEEDER_TABLE} SET state = 'feeding'")
    board.intake(replace(board.ticket, branch=OTHER))
    recorded = Recorded(board)

    assert board.feed() == []

    assert rows(board.queue.path)[board.key]["state"] == "feeding"
    assert list(flags(board)) == [board.key] and recorded.writes() == recorded.before
    board.intake(board.ticket)
    assert board.feed() == [board.key] and flags(board) == {}


@pytest.mark.parametrize(("change", "comments_read"), [
    ({"branch": None}, False), ({"linear_id": None}, True), ({}, False),
    ({"linear_id": ""}, True), ({"linear_id": " "}, True), ({"linear_id": " ", "branch": None}, True),
])
def test_an_unread_go_keeps_its_paths_while_the_branch_is_held(
    tmp_path: Path, change: dict[str, str | None], comments_read: bool
) -> None:
    board = Board(tmp_path, "linear", shared=False)
    body = board.ticket.body.replace("Risk: low", "Risk: low\nTouches: lib/x.py")
    first = replace(board.ticket, body=body)
    second = replace(first, key="AUT-8", linear_id="uuid-AUT-8", branch="max/aut-8-x", url="https://linear.app/8")
    post, read = board.linear.post_linear_comment, board.linear.linear_comments

    def lost(issue_id: str, text: str) -> str:
        posted = post(issue_id, text)
        if "kind=go" in text:
            raise TimeoutError("sent, no answer")
        return posted

    def unreadable(issue_id: str) -> list[Any]:
        raise RuntimeError("comments not read")

    board.intake(first)
    board.linear.post_linear_comment = lost  # type: ignore[method-assign]
    assert board.feed() == []
    board.linear.post_linear_comment = post  # type: ignore[method-assign]
    if not comments_read:
        board.linear.linear_comments = unreadable  # type: ignore[method-assign]
    if not change:
        board.github.pulls[(board.repo, 501)]["head"] = OTHER
    board.intake(replace(first, **change), second)

    assert [board.feed(), board.feed()] == [[], []]

    items = rows(board.queue.path)
    assert (items["AUT-7"]["state"], items["AUT-8"]["state"]) == ("error", "waiting-blocked")
    assert "lib/x.py" in items["AUT-8"]["waiting_reason"]
    assert list(flags(board)) == [board.key] and list(board.github.pulls) == [(board.repo, 501)]
    board.linear.linear_comments = read  # type: ignore[method-assign]
    board.github.pulls[(board.repo, 501)]["head"] = board.branch
    board.intake(first, second)
    assert board.feed() == ["AUT-7"] and flags(board) == {}
    assert [item["kind"] for item in headers(board.linear.posted["uuid-AUT-7"])] == ["brief", "go"]


@pytest.mark.parametrize("later", ["no-capacity", "refused-harness", "paused"])
def test_a_wrong_pull_stays_held_before_other_waits(tmp_path: Path, later: str) -> None:
    board = Board(tmp_path, "linear", shared=False)
    interrupted(board, "brief")
    pull = board.github.pulls[(board.repo, 501)]
    pull["head"] = OTHER
    recorded = Recorded(board)
    reason = f"AUT-7 PR #501 is not on its gitBranchName {board.branch!r}"
    assert board.feed() == []
    if later == "no-capacity":
        board.feeder.machines = None
    elif later == "refused-harness":
        board.feeder.config = replace(board.feeder.config, refused_harnesses=("claude",))
    else:
        with board.queue.connect() as connection:
            intake_pause.pause(connection, actor="max", now=1.0)

    assert board.feed() == []

    recorded.held(reason)
    pull["head"] = board.branch
    assert board.feed() == ([board.key] if later == "paused" else []), "a pause does not stop a feed that began"
    assert flags(board) == {} and rows(board.queue.path)[board.key]["waiting_reason"] != reason


@pytest.mark.parametrize("body", ["No template", "missing target"])
@pytest.mark.parametrize("recorded_number", [True, False])
def test_a_wrong_owned_pull_is_held_before_a_refusal(tmp_path: Path, body: str, recorded_number: bool) -> None:
    board = Board(tmp_path, "linear")
    number = board.pull(ownership.marker_line("alice"), author="maxharris1")
    board.github.pulls[(board.repo, number)]["head"] = OTHER
    board.put(pr_number=str(number) if recorded_number else None)
    text = body if body == "No template" else board.ticket.body.replace(
        "Risk: low", "Risk: low\nTarget branch: not-there")
    board.intake(replace(board.ticket, body=text))
    recorded = Recorded(board)

    assert board.feed() == []

    recorded.held(f"AUT-7 PR #{number} is not on its gitBranchName {board.branch!r}")
    board.github.pulls[(board.repo, number)]["head"] = board.branch
    assert board.feed() == [] and flags(board) == {}
    state = rows(board.queue.path)[board.key]["state"]
    assert state == ("refused-intake" if body == "No template" else "waiting-blocked")


def test_a_failed_pull_read_keeps_the_strict_hold(tmp_path: Path) -> None:
    board = Board(tmp_path, "linear", shared=False)
    interrupted(board, "brief")
    board.github.pulls[(board.repo, 501)]["head"] = OTHER
    assert board.feed() == []
    known, recorded = flags(board), Recorded(board)
    board.github.fail["pull_state"] = 1
    board.now[0] += 60

    assert board.feeder.feed_once().errors == 1

    assert flags(board) == known and list(known) == [board.key]
    item = rows(board.queue.path)[board.key]
    assert item["state"] == "waiting-blocked" and "PR was not read" in item["waiting_reason"]
    assert recorded.writes() == recorded.before


def test_a_failed_first_pull_read_raises_no_flag(tmp_path: Path) -> None:
    board = Board(tmp_path, "linear", shared=False)
    interrupted(board, "brief")
    recorded = Recorded(board)
    board.github.fail["pull_state"] = 1

    assert board.feed() == [] and flags(board) == {} and recorded.writes() == recorded.before
    assert board.feed() == [board.key]


def triage(tmp_path: Path) -> Board:
    board = Board(tmp_path, "linear")
    (project,) = board.feeder.config.projects
    assert project.intake is not None
    board.feeder.config = replace(board.feeder.config, projects=(
        replace(project, intake=replace(project.intake, natural_linear_state="Triage")),))
    board.linear.linear_intake = (  # type: ignore[method-assign]
        lambda ids, state, assignees: list(board.linear.issues) if state == "Triage" else [])
    return board


@pytest.mark.parametrize("case", ["missing", "malformed", "missing-id", "feeder-branch", "owned-branch", "owned-pull"])
def test_shared_natural_intake_holds_invalid_branch(tmp_path: Path, case: str) -> None:
    board = triage(tmp_path)
    change = {"missing": {"branch": None}, "malformed": {"branch": "max/aut-7..x"}, "missing-id": {"linear_id": None}}
    if case == "feeder-branch":
        with board.queue.connect() as connection:
            connection.execute(
                f"INSERT INTO {FEEDER_TABLE} (repo, issue, tracker, title, harness, risk, state, branch,"
                " issue_created_at, first_seen_at, seen_at)"
                " VALUES (?, ?, 'linear', 'x', 'claude', 'low', 'waiting-blocked', ?, 1, 1, 1)",
                (board.repo, board.key, OTHER))
    elif case == "owned-branch":
        board.put(branch=OTHER)
    elif case == "owned-pull":
        number = board.pull(ownership.marker_line("alice"), author="maxharris1")
        board.github.pulls[(board.repo, number)]["head"] = OTHER
        board.put(pr_number=str(number))
    board.intake(replace(board.ticket, **change.get(case, {})))
    recorded = Recorded(board)

    board.feed()

    assert list(flags(board)) == [board.key] and recorded.writes() == recorded.before
    with board.queue.connect() as connection:
        intake_pause.pause(connection, actor="max", now=1.0)
    board.feed()
    assert list(flags(board)) == [board.key], "a pause does not read natural intake"
    with board.queue.connect() as connection:
        intake_pause.resume(connection)
        connection.execute(f"UPDATE {FEEDER_TABLE} SET branch = ?", (board.branch,))
    for pull in board.github.pulls.values():
        pull["head"] = board.branch
    if case == "owned-branch":
        board.put()
    board.intake(board.ticket)
    board.feed()
    assert flags(board) == {} and len(board.github.pulls) == 1
    assert ("intake-clarify", "grok") in recorded.writes()["jobs"]


class Cached(GitHub):
    """Lists open pull requests as GitHubIntakeClient does: from its cache for OPEN_PULLS_TTL seconds."""

    listed: tuple[float, dict[int, OpenPull]] | None = None

    def open_pull_commits(self, repo: str) -> dict[int, OpenPull]:
        if self.listed is None or self.clock() - self.listed[0] >= OPEN_PULLS_TTL:
            self.listed = (self.clock(), super().open_pull_commits(repo))
        return self.listed[1]


@pytest.mark.parametrize("natural", [True, False])
def test_a_found_pull_is_checked_before_it_is_owned(tmp_path: Path, natural: bool) -> None:
    board = triage(tmp_path) if natural else Board(tmp_path, "linear")
    board.github.__class__ = Cached
    board.github.clock = lambda: board.now[0]
    number = board.pull(ownership.marker_line("alice"), author="maxharris1")
    board.put()
    assert board.github.open_pull_commits(board.repo)[number].branch == board.branch
    board.github.pulls[(board.repo, number)]["head"] = "max/aut-7-old"
    recorded = Recorded(board)
    board.now[0] += 10

    for wait in (0, OPEN_PULLS_TTL):  # the cached list, then a fresh one
        board.now[0] += wait
        board.feeder.feed_once()
        assert flags(board) == {board.key: f"AUT-7 PR #{number} is not on its gitBranchName {board.branch!r}"}
        assert recorded.writes() == recorded.before and board.told() == []

    board.github.pulls[(board.repo, number)]["head"] = board.branch
    board.feed()
    owned = board.row()
    assert owned is not None and owned.pr_number == str(number) and flags(board) == {}


def test_a_failed_pull_read_keeps_the_natural_flag(tmp_path: Path) -> None:
    board = triage(tmp_path)
    number = board.pull(ownership.marker_line("alice"), author="maxharris1")
    board.github.pulls[(board.repo, number)]["head"] = OTHER
    board.put(pr_number=str(number))
    board.feed()
    known, read = flags(board), board.github.branch_pulls

    def fails(repo: str, branch: str) -> tuple[int, ...]:
        raise RuntimeError("pulls not read")

    board.github.branch_pulls = fails  # type: ignore[method-assign]
    board.now[0] += 60
    assert board.feeder.feed_once().errors == 1
    assert flags(board) == known and list(known) == [board.key]
    board.github.branch_pulls = read  # type: ignore[method-assign]
    board.github.pulls[(board.repo, number)]["head"] = board.branch
    board.feed()
    assert flags(board) == {}


@pytest.mark.parametrize("state", ["fed", "done", "closed"])
def test_historical_rows_stay_readable(tmp_path: Path, state: str) -> None:
    board = Board(tmp_path, "linear")
    assert board.feed() == [board.key]
    with board.queue.connect() as connection:
        connection.execute(f"UPDATE {FEEDER_TABLE} SET state = ?, branch = 'factory/aut-7'", (state,))
    kept = {name: value for name, value in rows(board.queue.path)[board.key].items() if name != "seen_at"}
    recorded = Recorded(board)

    board.now[0] += 60
    report = board.feeder.feed_once()

    assert (report.fed, report.errors, report.blocked) == ((), 0, 0)
    assert kept.items() <= rows(board.queue.path)[board.key].items()
    with board.queue.connect() as connection:
        ((key, shown),) = [(item["issue"], item["state"]) for item in feeder_items(connection)]
    assert (key, shown) == (board.key, state)
    assert flags(board) == {} and recorded.writes() == recorded.before


@pytest.mark.parametrize(("shared", "branch"), [(False, "factory/issue-7"), (True, "factory/alice/issue-7")])
def test_github_intake_keeps_issue_branch(tmp_path: Path, shared: bool, branch: str) -> None:
    board = Board(tmp_path, "github", shared=shared)

    assert board.feed() == ["501"]

    assert list(board.github.branches) == [(board.repo, branch)]
    assert board.github.pulls[(board.repo, 501)]["head"] == rows(board.queue.path)["7"]["branch"] == branch
    assert flags(board) == {}


def test_strict_intake_writes_native_branch_verbatim(tmp_path: Path) -> None:
    board = Board(tmp_path, "linear")
    board.intake(replace(board.ticket, branch=NATIVE))
    claims: list[ownership.Owned | None] = []
    board.github.before = lambda step: claims.append(board.row())

    assert board.feed() == [board.key]

    assert claims and all(row is not None and row.branch == NATIVE for row in claims)
    assert list(board.github.branches) == [(board.repo, NATIVE)]
    assert board.github.pulls[(board.repo, 501)]["head"] == NATIVE
    assert rows(board.queue.path)[board.key]["branch"] == NATIVE
    assert all("factory/aut-7" not in call for call in board.github.calls)


@pytest.mark.parametrize("existing_pull", [False, True])
def test_refeed_reuses_existing_work_once(tmp_path: Path, existing_pull: bool) -> None:
    board = Board(tmp_path, "linear")
    board.intake(replace(board.ticket, branch=NATIVE))
    board.github.fail["pull"] = 1

    assert board.feed() == []
    assert list(board.github.branches) == [(board.repo, NATIVE)]
    assert not board.github.pulls
    if existing_pull:
        board.github.pulls[(board.repo, 500)] = {
            "head": NATIVE, "base": "dev", "body": ownership.marker_line("alice"),
        }
    assert board.feed() == [board.key]

    assert len(board.github.commits) == 1
    assert board.github.calls.count(f"branch:{board.repo}:{NATIVE}") == 1
    assert [pull["head"] for pull in board.github.pulls.values()] == [NATIVE]
    with board.queue.connect() as connection:
        owned = ownership.rows(connection, board.repo)
    number = "500" if existing_pull else "501"
    assert [(row.issue, row.branch, row.pr_number) for row in owned] == [(board.key, NATIVE, number)]
    comments = board.linear.posted["uuid-AUT-7"]
    assert [item["kind"] for item in headers(comments)] == ["brief", "go"]
    assert f"#{number} on branch `{NATIVE}`" in comments[0].body


INVALID = [None, "", " Max/AUT-7", "Max/AUT-7 ", "Max/AUT-7..x", "Max//AUT-7", "Max/AUT-8-x"]


class Tracker:
    def __init__(self, branch: str | None = NATIVE, **changes: Any):
        self.issue: dict[str, Any] | None = {**live.linear_issue(identifier="AUT-7"), "gitBranchName": branch}
        self.gh = live.FakeGh(live.FACTORY.format(tickets="linear", ship="handoff"))
        self.config = replace(live.config(linear=True), **changes)
        self.source = LivePollSource(
            self.config, environ={"LINEAR_KEY": "key"}, gh_runner=self.gh, linear_transport=self.answer)
        self.project = self.config.projects[0]
        self.issue_reads = 0

    def answer(self, url: str, headers: object, body: bytes, timeout: float) -> HTTPResult:
        if json.loads(body)["query"] == LINEAR_STATES_QUERY:
            assert self.issue is not None
            node = {"identifier": "AUT-7", "branchName": self.issue["gitBranchName"],
                    "state": {"name": "In Progress", "type": "started"}}
            return HTTPResult(200, json.dumps({"data": {"issues": {"nodes": [node]}}}))
        self.issue_reads += 1
        return HTTPResult(200, json.dumps({"data": {"issue": self.issue}}))

    def heads(self) -> list[str]:
        return [part for call in self.gh.calls for part in call if part.startswith("head=")]

    def closed(self) -> bool:
        ref = TicketRef("acme/widgets", "AUT-7", "linear")
        self.source.begin_cycle()
        assert self.source.linear_states((ref,)) is not None
        return bool(self.source.closed_pulls((ref,)))

    def ticket(self, **values: Any) -> Any:
        assert self.issue is not None
        return self.source._linear_ticket(self.project, self.issue, **values)


def test_poll_source_reads_the_native_branch_verbatim() -> None:
    tracker = Tracker()

    found = tracker.source.linear_branch_identity(tracker.project, "AUT-7", expected_linear_id="issue-id")
    ticket = tracker.ticket()

    assert (found.linear_id, found.identifier, found.branch) == ("issue-id", "AUT-7", NATIVE)
    assert (ticket.git_branch_name, ticket.pr_number) == (NATIVE, "12")
    assert tracker.heads() == [f"head=acme:{NATIVE}"]
    assert tracker.issue is not None
    tracker.issue["gitBranchName"] = OTHER
    assert tracker.source.linear_branch_identity(tracker.project, "AUT-7").branch == OTHER, "it is read again"


@pytest.mark.parametrize("change", [
    *({"gitBranchName": branch} for branch in INVALID), {"identifier": "OPS-3"}, {"identifier": None}, {"id": None},
    {"id": " "}, {"id": "another"}, {"project": {"id": "project-2"}}, {"project": None}, None,
])
def test_linear_branch_identity_refuses(change: dict[str, Any] | None) -> None:
    tracker = Tracker()
    tracker.issue = None if change is None else {**(tracker.issue or {}), **change}

    with pytest.raises(LinearBranchInvalid) as refused:
        tracker.source.linear_branch_identity(tracker.project, "AUT-7", expected_linear_id="issue-id")

    assert "AUT-7" in str(refused.value)
    if change is None:
        assert str(refused.value) == "Linear has no ticket AUT-7"
    elif "gitBranchName" in change:
        assert str(refused.value) == validate_linear_branch(change["gitBranchName"], issue_key="AUT-7")


@pytest.mark.parametrize("branch", [OTHER, *INVALID])
def test_poll_source_ignores_an_invalid_or_changed_branch(branch: str | None) -> None:
    tracker = Tracker()
    tracker.gh.branch_pulls = [{"number": 12, "state": "closed"}]
    tracker.gh.pull = {"state": "closed"}
    assert tracker.closed() and tracker.closed() and tracker.heads() == [f"head=acme:{NATIVE}"]
    assert tracker.issue is not None
    tracker.issue["gitBranchName"] = branch
    tracker.gh.branch_pulls = []
    tracker.gh.calls.clear()

    assert not tracker.closed() and not tracker.closed()

    assert tracker.heads() == ([f"head=acme:{OTHER}"] if branch == OTHER else [])
    tracker.gh.calls.clear()
    ticket = tracker.ticket()
    assert (ticket.git_branch_name, ticket.pr_number) == (OTHER if branch == OTHER else None, None)
    assert len(tracker.heads()) == (branch == OTHER)


@pytest.mark.parametrize("branch", [NATIVE, OTHER, " Max/AUT-7"])
def test_a_reused_linear_read_is_dropped_when_its_branch_changed(branch: str) -> None:
    tracker = Tracker(linear_webhook=LinearWebhookConfig("127.0.0.1", 8787, Path("/nonexistent")))
    ref = TicketRef("acme/widgets", "AUT-7", "linear")
    tracker.closed()
    tracker.source.tracked_tickets((ref,))
    assert tracker.issue is not None and tracker.issue_reads == 1
    tracker.issue = {**tracker.issue, "gitBranchName": branch}
    tracker.closed()

    (ticket,) = tracker.source.tracked_tickets((ref,))

    assert tracker.issue_reads == (1 if branch == NATIVE else 2)
    assert ticket.git_branch_name == (None if branch == " Max/AUT-7" else branch)


@pytest.mark.parametrize("head", [None, {}, {"ref": OTHER}, {"ref": NATIVE.lower()}])
def test_a_pull_request_on_another_head_is_not_the_tickets(head: dict[str, str] | None) -> None:
    tracker = Tracker()
    tracker.gh.branch_pulls = [{"number": 12, "state": "open", "head": head}]
    assert tracker.ticket().pr_number is None


@pytest.mark.parametrize("branch", [None, "", "factory/aut 7", "Max/AUT-8-x"])
def test_poll_source_keeps_historical_pulls_readable(branch: str | None) -> None:
    tracker = Tracker(branch)
    assert tracker.ticket(known_pr="22").pr_number == "22"
    fed = tracker.source.fed_pulls._connection
    fed.execute(f"CREATE TABLE {FEEDER_TABLE} (repo, issue, ticket_id, pr_number)")
    fed.execute(f"INSERT INTO {FEEDER_TABLE} VALUES ('acme/widgets', 'AUT-7', 'AUT-7', '31')")
    ticket = tracker.ticket(fresh=True)
    assert (ticket.pr_number, ticket.git_branch_name, tracker.heads()) == ("31", None, [])


class Poll:
    """A trusted go on AUT-7 in Linear, read by the real source and dispatched."""

    def __init__(self, root: Path, branch: str | None):
        self.tracker = Tracker(branch)
        self.gh = self.tracker.gh
        self.gh.branch_pulls = []
        self.queue = SQLiteJobQueue(root / "orch.db", clock=lambda: 10)
        self.dispatcher = Dispatcher(
            self.queue.path, self.queue, trusted_logins={"github": {}, "linear": {"linear:user-1": {"grok-bot"}}},
            review_actions=Mock(), grok_delivery=Mock())

    def name(self, branch: str | None) -> None:
        assert self.tracker.issue is not None
        self.tracker.issue["gitBranchName"] = branch

    def say(self, body: str, user: str = "user-1", edited: bool = False) -> None:
        assert self.tracker.issue is not None
        self.tracker.issue["comments"]["nodes"].append({
            "id": "said-1", "body": body, "createdAt": "2026-11-11T13:00:00Z", "user": {"id": user},
            **({"editedAt": "2026-11-11T13:05:00Z"} if edited else {}),
        })

    def state(self) -> str:
        with self.queue.connect() as connection:
            return str(connection.execute("SELECT workflow_state FROM ticket_state").fetchone()[0])

    def know_pull(self, number: str, head: dict[str, object]) -> None:
        self.gh.pull = {"state": "open", "head": head}
        with self.queue.connect() as connection:
            connection.execute(
                "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, 'AUT-7', 'linear', 0)",
                ("acme/widgets",))
            connection.execute(
                f"INSERT INTO {SOURCES_TABLE} (repo, ticket_id, source, pr_number) VALUES (?, 'AUT-7', 'AUT-7', ?)",
                ("acme/widgets", number))

    def open_source(self, **values: Any) -> LivePollSource:
        return LivePollSource(
            self.tracker.config, environ={"LINEAR_KEY": "key"}, gh_runner=self.gh, linear_transport=self.transport,
            error_sink=self.dispatcher.record_poll_error, **values)

    def once(self, source: LivePollSource | None = None) -> dict[str, str]:
        self.dispatcher.poll_once(source or self.open_source())
        with self.queue.connect() as connection:
            return dict(connection.execute(
                "SELECT ticket_id, detail FROM needs_attention WHERE reason = 'linear-branch-held'").fetchall())

    def transport(self, url: str, headers: object, body: bytes, timeout: float) -> HTTPResult:
        if json.loads(body)["query"].startswith("query FactoryPoll"):
            return live.linear_transport_for(self.tracker.issue or {})(url, headers, body, timeout)
        return self.tracker.answer(url, headers, body, timeout)

    def handled(self) -> list[str]:
        with self.queue.connect() as connection:
            return [row[0] for row in connection.execute("SELECT comment_id FROM handled_comments")]

    def target(self) -> tuple[str, str | None]:
        """Where a cloud build pushes, and its pull request."""
        job = self.queue.claim("claude")
        assert job is not None and job.request.action == "build" and self.queue.claim("claude") is None
        factory = self.tracker.source._factory(self.tracker.project)
        return target_branch_from_job(job, factory), json.loads(job.request.detail or "{}")["pr_number"]


@pytest.mark.parametrize("branch", INVALID)
def test_a_go_waits_until_linear_names_a_usable_branch(tmp_path: Path, branch: str | None) -> None:
    poll = Poll(tmp_path, branch)

    for _ in range(2):
        assert poll.once() == {"AUT-7": validate_linear_branch(branch, issue_key="AUT-7")}
        assert not poll.queue.outstanding() and not poll.handled()

    poll.name(NATIVE)
    assert poll.once() == {} and poll.target() == (NATIVE, None)


def test_a_failed_build_is_not_retried_without_a_usable_branch(tmp_path: Path) -> None:
    poll = Poll(tmp_path, NATIVE)
    assert poll.once() == {} and poll.target() == (NATIVE, None)
    with poll.queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'failed'")

    poll.name("Max/AUT-7..x")
    assert list(poll.once()) == ["AUT-7"] and poll.queue.claim("claude") is None

    poll.name(NATIVE)
    assert poll.once() == {} and poll.target() == (NATIVE, None)


def test_a_held_ticket_that_ends_drops_its_flag(tmp_path: Path) -> None:
    poll = Poll(tmp_path, None)
    assert list(poll.once()) == ["AUT-7"]
    with poll.queue.connect() as connection:
        write_workflow_state(connection, "acme/widgets", "AUT-7", "abandoned", source="test", at=10.0)
    assert poll.once() == {}


@pytest.mark.parametrize("branch", ["feature/manually-imported", None, "Max/AUT-7..x", OTHER])
def test_a_go_on_a_known_pull_request_stays_on_its_branch(tmp_path: Path, branch: str | None) -> None:
    poll = Poll(tmp_path, branch)
    poll.know_pull("22", {"ref": "feature/manually-imported"})
    assert poll.once() == {} and poll.target() == ("feature/manually-imported", "22")


@pytest.mark.parametrize(("head_repo", "target"), [
    ({"full_name": "someone/widgets"}, None),
    (None, None),  # GitHub's answer once the head repository is deleted
    ({"full_name": "Acme/Widgets"}, ("patch-1", "22")),
])
def test_only_a_pull_request_of_this_repo_gives_its_branch(
    tmp_path: Path, head_repo: dict[str, str] | None, target: tuple[str, str] | None
) -> None:
    poll = Poll(tmp_path, "Max/Team/AUT-7..bad")
    batch, _ = _batch_gh(number=22, changed_files=0)
    batch.factory, batch.comments, poll.gh = poll.gh.factory, [], batch
    pull = {**batch.pull, "head": {**batch.pull["head"], "ref": "patch-1", "repo": head_repo}}
    poll.know_pull("22", pull["head"])
    batch.pull = pull
    now = [1000.0]
    source = poll.open_source(clock=lambda: now[0])

    seen = [list(poll.once(source))]
    assert not _graphql_calls(batch), "the first read is REST"
    now[0] = 1200.0
    seen.append(list(poll.once(source)))
    assert _graphql_calls(batch), "the second read is a GraphQL snapshot"

    assert seen == ([["AUT-7"]] * 2 if target is None else [[], []])
    if target is None:
        assert poll.queue.claim("claude") is None and not poll.handled()
    else:
        assert poll.target() == target


ABANDONED = "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator state=abandoned -->\nMax dropped it.\n"


@pytest.mark.parametrize(("user", "state", "edited", "ends"), [
    ("user-1", "abandoned", False, True),
    ("stranger", "abandoned", False, False),
    ("user-1", "abandoned", True, False),
    ("user-1", "building", False, False),
])
def test_only_a_trusted_abandonment_passes_the_hold(
    tmp_path: Path, user: str, state: str, edited: bool, ends: bool
) -> None:
    poll = Poll(tmp_path, NATIVE)
    assert poll.once() == {} and len(poll.queue.outstanding()) == 1
    poll.name("Max/Team/AUT-7..broken")
    poll.say(ABANDONED.replace("abandoned", state), user, edited)

    held = poll.once()

    assert (bool(held), poll.state()) == ((False, "abandoned") if ends else (True, "building"))
    assert ("said-1" in poll.handled()) is ends
    assert poll.once() == held and bool(poll.queue.outstanding()) is not ends
    if ends:
        assert poll.queue.claim("claude") is None
        poll.name(NATIVE)
        assert poll.once() == {} and poll.queue.claim("claude") is None


def test_a_ticket_abandoned_before_it_had_a_branch_never_starts(tmp_path: Path) -> None:
    poll = Poll(tmp_path, None)
    assert list(poll.once()) == ["AUT-7"]
    poll.say(ABANDONED)
    assert poll.once() == {} and poll.state() == "abandoned"
    poll.name(NATIVE)
    assert poll.once() == {} and poll.queue.claim("claude") is None


def test_a_fresh_read_keeps_the_pull_request_the_poll_found() -> None:
    tracker = Tracker("feature/manually-imported")
    tracker.gh.pull = {"state": "open", "head": {"ref": "feature/manually-imported"}}
    ref = TicketRef("acme/widgets", "AUT-7", "linear")
    (polled,) = tracker.source.tracked_tickets((replace(ref, pr_number="22"),))
    fresh = tracker.source.fresh_ticket(ref)
    assert fresh is not None and (fresh.pr_number, fresh.git_branch_name) == (polled.pr_number, polled.git_branch_name)
    assert (fresh.pr_number, fresh.git_branch_name) == ("22", "feature/manually-imported")


def live_intake(board: Board, branch: str | None) -> dict[str, Any]:
    ticket = board.ticket
    node = {
        "id": ticket.linear_id, "identifier": ticket.key, "title": ticket.title, "description": ticket.body,
        "url": ticket.url, "gitBranchName": branch, "priority": 3, "createdAt": "1970-01-01T00:00:50Z",
        "project": {"id": "proj-1"}, "assignee": {"id": OUR_USER}, "creator": {"id": ticket.applied_by},
        "history": {"nodes": [], "pageInfo": {"hasNextPage": False}},
    }
    source = SimpleNamespace(_linear_request=lambda payload: {"data": {"issues": {"nodes": [dict(node)]}}})
    client = LinearIntakeClient(source, {"proj-1": board.repo})
    board.linear.linear_intake = client.linear_intake  # type: ignore[method-assign]
    return node


def test_linear_intake_client_feeds_the_native_branch_verbatim(tmp_path: Path) -> None:
    board = Board(tmp_path, "linear")
    live_intake(board, NATIVE)
    interrupted(board, "pull")

    assert board.feed() == [board.key] and board.feed() == []

    assert list(board.github.branches) == [(board.repo, NATIVE)] and len(board.github.commits) == 1
    assert [pull["head"] for pull in board.github.pulls.values()] == [NATIVE]
    assert rows(board.queue.path)[board.key]["branch"] == NATIVE
    owned = board.row()
    assert owned is not None and (owned.branch, owned.linear_id) == (NATIVE, board.ticket.linear_id)


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("branch", [OTHER, *INVALID])
def test_linear_intake_client_holds_an_invalid_branch(tmp_path: Path, branch: str | None, recovery: bool) -> None:
    board = Board(tmp_path, "linear")
    node = live_intake(board, NATIVE)
    if recovery:
        interrupted(board, "pull")
    elif branch == OTHER:
        board.put(branch=NATIVE)
    node["gitBranchName"] = branch
    recorded = Recorded(board)

    assert [board.feed(), board.feed()] == [[], []]

    recorded.held(validate_linear_branch(branch or None, issue_key=board.key) or
                  f"AUT-7 gitBranchName {OTHER!r} is not its recorded"
                  f" {'feeder' if recovery else 'ownership'} branch {NATIVE!r}")
    node["gitBranchName"] = NATIVE
    assert board.feed() == [board.key] and list(board.github.branches) == [(board.repo, NATIVE)]


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Iterator[Desk]:
    with opened(tmp_path, monkeypatch, capsys, "linear") as found:
        found.team.ticket("AUT-7", assignee="alice").branch = NATIVE
        yield found


@pytest.mark.parametrize("with_pull", [False, True])
def test_takeover_attaches_the_native_branch_once(desk: Desk, with_pull: bool) -> None:
    number = str(desk.pull(NATIVE).number) if with_pull else None
    assert desk.run("takeover", REPO, "aut-7") == 0
    row, writes = desk.rows()["AUT-7"], len(desk.standin.writes)
    assert (row.branch, row.pr_number, row.linear_id) == (NATIVE, number, desk.standin.linear["AUT-7"].id)

    assert desk.run("takeover", REPO, "AUT-7") == 0

    assert desk.out == "AUT-7 is this Factory's already.\n"
    assert desk.rows() == {"AUT-7": row} and len(desk.standin.writes) == writes == int(with_pull)


@pytest.mark.parametrize("branch", INVALID)
@pytest.mark.parametrize("argv", [(), ("--pr", "none"), ("--pr", "1")])
def test_takeover_refuses_an_invalid_linear_branch(desk: Desk, branch: str | None, argv: tuple[str, ...]) -> None:
    desk.pull(NATIVE)
    desk.standin.linear["AUT-7"].branch = branch  # type: ignore[assignment]
    assert desk.run("takeover", REPO, "AUT-7", *argv) == 1
    assert desk.err == f"orch ownership takeover: {validate_linear_branch(branch, issue_key='AUT-7')}\n"
    assert desk.rows() == {} and desk.standin.writes == []


def test_takeover_needs_a_linear_ticket_in_the_project(desk: Desk) -> None:
    number = desk.pull("feature/by-hand").number
    desk.standin.linear["AUT-7"].project = "another"
    for ticket, reason in (("AUT-7", f"AUT-7 is not in a Linear project of {REPO}"),
                           (f"pr:{number}", f"Linear has no ticket pr:{number}")):
        assert desk.run("takeover", REPO, ticket, "--pr", str(number)) == 1 and reason in desk.err
    assert desk.rows() == {} and desk.standin.writes == []


STALE = f"AUT-7 gitBranchName {NATIVE!r} is not its recorded ownership branch {OTHER!r}"


def test_no_pr_takeover_refuses_a_stale_branch(desk: Desk) -> None:
    desk.put("AUT-7", "owned", ticket_id="AUT-7", branch=OTHER)
    before = desk.rows()
    assert desk.run("takeover", REPO, "AUT-7") == 1
    assert STALE in desk.err and "--pr none" in desk.err
    assert desk.rows() == before and desk.standin.writes == []
    assert desk.run("takeover", REPO, "AUT-7", "--pr", "none") == 0
    assert desk.rows()["AUT-7"].branch == NATIVE and desk.standin.writes == []


@pytest.mark.parametrize("branch", [OTHER, NATIVE])
@pytest.mark.parametrize("argv", [(), ("--pr", "none"), ("--pr", "1")])
def test_takeover_refuses_another_recorded_linear_issue(desk: Desk, branch: str, argv: tuple[str, ...]) -> None:
    if argv == ("--pr", "1"):
        desk.pull(NATIVE)
    desk.put("AUT-7", "owned", ticket_id="AUT-7", branch=branch, linear_id="different")
    desk.job("AUT-7")
    before, found = desk.rows(), desk.standin.linear["AUT-7"].id
    assert desk.run("takeover", REPO, "AUT-7", *argv) == 1
    assert desk.err == f"orch ownership takeover: AUT-7 is Linear issue {found!r}, not the recorded 'different'\n"
    assert (desk.rows(), desk.job_states(), desk.standin.writes) == (before, ["queued"], [])


def test_takeover_of_the_recorded_linear_issue_begins_on_the_current_branch(desk: Desk) -> None:
    found = desk.standin.linear["AUT-7"].id
    desk.put("AUT-7", "owned", ticket_id="AUT-7", branch=OTHER, linear_id=found)
    desk.job("AUT-7")
    assert desk.run("takeover", REPO, "AUT-7", "--pr", "none") == 0
    row = desk.rows()["AUT-7"]
    assert (row.branch, row.linear_id, desk.job_states()) == (NATIVE, found, ["cancelled"])


@pytest.mark.parametrize("pull", [False, True])
@pytest.mark.parametrize("branch", [NATIVE, *INVALID])
def test_seed_keep_cannot_pass_an_invalid_branch(desk: Desk, branch: str | None, pull: bool) -> None:
    number = str(desk.pull(OTHER).number) if pull else None
    desk.put("AUT-7", ticket_id="AUT-7", branch=OTHER, pr_number=number)
    desk.standin.linear["AUT-7"].branch = branch  # type: ignore[assignment]
    before, fits = desk.rows(), pull and branch == NATIVE
    assert desk.run("seed", "--yes", "--keep", "AUT-7") == (0 if fits else 1)
    if fits:
        assert desk.states() == {"AUT-7": "owned"}, "a recorded pull request stays the ticket's"
        return
    reason = validate_linear_branch(branch, issue_key="AUT-7") or STALE
    assert f"undecided  {REPO} AUT-7  {f'PR #{number}' if number else 'no PR'}  {reason}" in desk.out
    assert desk.rows() == before and desk.standin.writes == []


@pytest.mark.parametrize("change", [{"branch": OTHER}, {"branch": "Max/AUT-7..x"}, {"id": "another"}])
def test_seed_reads_the_branch_again_before_it_keeps_a_ticket(desk: Desk, change: dict[str, str]) -> None:
    issue = desk.standin.linear["AUT-7"]
    desk.put("AUT-7", ticket_id="AUT-7", branch=NATIVE, linear_id=issue.id)
    before = desk.rows()
    renamed = lambda: [setattr(issue, name, value) for name, value in change.items()]
    assert desk.run("seed", answer="y\n", before_answer=renamed) == 1
    assert "AUT-7 is still waiting: " in desk.err and desk.rows() == before


def test_status_and_seed_read_historical_rows(desk: Desk) -> None:
    pull = desk.pull("factory/aut-7")
    desk.put("AUT-7", ticket_id="AUT-7", pr_number=str(pull.number), branch="factory/aut-7")
    with desk.connect() as connection:
        ownership.bind(connection, "alice", 1.0)
        ownership.activate(connection, "alice", {REPO: "linear"}, 1.0)
    before = desk.rows()
    assert desk.run("status") == 0
    assert f"{REPO} AUT-7  unconfirmed  PR #{pull.number}  by activation" in desk.out
    assert desk.run("seed", answer="n\n") == 1
    assert f"keep       {REPO} AUT-7  PR #{pull.number} by alice" in desk.out
    assert desk.rows() == before and desk.standin.writes == []
