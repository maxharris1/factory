from dataclasses import replace
from pathlib import Path

import pytest

from lib import ownership
from lib.feeder.runner import validate_linear_branch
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


@pytest.mark.parametrize("branch", [None, " Max/AUT-7", "Max//AUT-7", "Max/AUT-8"])
def test_strict_intake_holds_invalid_branch(tmp_path: Path, branch: str | None) -> None:
    board = Board(tmp_path, "linear")
    board.intake(replace(board.ticket, branch=branch))

    board.feed()

    item = rows(board.queue.path)[board.key]
    assert item["state"] == "waiting-blocked", board.github.calls
    assert item["waiting_reason"] == validate_linear_branch(branch, issue_key=board.key)
    assert board.github.branches == {}
    assert board.github.pulls == {}
    assert board.row() is None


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
