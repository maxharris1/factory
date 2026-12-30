import copy
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from lib import intake_pause, ownership
from lib.feeder import FEEDER_TABLE, feeder_items
from lib.feeder.runner import validate_linear_branch
from lib.pr_title import SOURCES_TABLE
from tests.test_feeder import headers, rows
from tests.test_feeder_ownership import Board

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
        interrupted(board, "brief")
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


def test_a_held_note_skips_a_pull_on_another_branch(tmp_path: Path) -> None:
    board = Board(tmp_path, "linear", shared=False)
    interrupted(board, "brief")
    board.github.pulls[(board.repo, 501)]["head"] = OTHER
    board.feeder.config = replace(board.feeder.config, refused_harnesses=("claude",))
    recorded = Recorded(board)

    assert board.feed() == []

    assert "refused_harnesses" in rows(board.queue.path)[board.key]["waiting_reason"]
    assert list(flags(board)) == [board.key] and recorded.writes() == recorded.before


@pytest.mark.parametrize("case", ["missing", "malformed", "missing-id", "feeder-branch", "owned-branch", "owned-pull"])
def test_shared_natural_intake_holds_invalid_branch(tmp_path: Path, case: str) -> None:
    board = Board(tmp_path, "linear")
    (project,) = board.feeder.config.projects
    assert project.intake is not None
    board.feeder.config = replace(board.feeder.config, projects=(
        replace(project, intake=replace(project.intake, natural_linear_state="Triage")),))
    board.linear.linear_intake = (  # type: ignore[method-assign]
        lambda ids, state, assignees: list(board.linear.issues) if state == "Triage" else [])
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
