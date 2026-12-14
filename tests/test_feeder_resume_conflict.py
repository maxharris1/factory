from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib.handoff import parse_comment
from tests.test_feeder import (
    LINEAR_FACTORY_MD,
    LINEAR_ORCH,
    MIXED_ORCH,
    FakeGitHub,
    headers,
    issue,
    linear_issue,
    make_feeder,
    rows,
)
from tests.test_feeder_gates import CLOSED_PULL, HOME, MERGED, OPEN, OPEN_PULL, flags, ref
from tests.test_feeder_template import journey_ticket, map_feeder
from tests.test_shared_holds import EXCLUSIVE_MD


def handoffs(github: FakeGitHub) -> dict[int, list[str]]:
    return {
        number: [header["kind"] for header in headers(comments)]
        for (_, number), comments in github.posted.items()
    }


def lose_response(monkeypatch: pytest.MonkeyPatch, github: FakeGitHub, number: int, kind: str) -> None:
    post = github.post_comment

    def interrupted(repo: str, pull: int, body: str) -> str:
        comment_id = post(repo, pull, body)
        if pull == number and parse_comment(body).as_dict()["kind"] == kind:
            monkeypatch.setattr(github, "post_comment", post)
            raise TimeoutError("lost response")
        return comment_id

    monkeypatch.setattr(github, "post_comment", interrupted)


@pytest.mark.parametrize(
    "a,b",
    [
        ("Touches: lib/a.py", "Touches: lib/b.py\nConflicts with: #1"),
        ("Touches: lib/a.py\nConflicts with: #2", "Touches: lib/b.py"),
        ("Touches: model/schema.py", "Touches: model/schema.py"),
        ("Conflicts with: #2", ""),
        ("", "Conflicts with: #501"),
    ],
    ids=["b-names-a", "a-names-b", "exclusive", "no-holder-lines", "pr-alias"],
)
@pytest.mark.parametrize("failure", ["labels", "lost-brief", "both"])
def test_pre_go_interruptions(tmp_path: Path, monkeypatch, a, b, failure) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3, factory_text=EXCLUSIVE_MD)
    github.issues[HOME] = [issue(1, body=a), issue(2, body=b), issue(3, body="Touches: lib/c.py")]
    both = failure == "both"
    if failure == "lost-brief":
        lose_response(monkeypatch, github, 501, "brief")
    else:
        github.fail["labels"] = 2 if both else 1
    assert feeder.feed_once().errors == (2 if both else 1)
    assert handoffs(github) == {
        501: ["brief"], 502: ["brief"] if both else ["brief", "go"], 503: ["brief", "go"]
    }
    original = rows(tmp_path / "orch.db")
    github.statuses = {ref(n): OPEN_PULL for n in (501, 502, 503)}
    holder, waiting = (501, 502) if both else (502, 501)
    for _ in range(3):
        feeder.feed_once()
        assert handoffs(github) == {
            holder: ["brief", "go"], waiting: ["brief"], 503: ["brief", "go"]
        }
    github.statuses[ref(holder)] = MERGED if both else CLOSED_PULL
    github.pulls[HOME, holder].update(state="closed", merged=both)
    for _ in range(2):
        feeder.feed_once()
        assert handoffs(github) == {n: ["brief", "go"] for n in (501, 502, 503)}
    recovered = rows(tmp_path / "orch.db")
    assert len(github.commits) == len(github.branches) == len(github.pulls) == 3
    for key, before in original.items():
        number = int(before["pr_number"])
        after = recovered[key]
        assert after["branch"] == before["branch"] == github.pulls[HOME, number]["head"]
        assert after["ticket_id"] == after["pr_number"] == str(number)
        assert after["brief_comment_id"] == github.posted[HOME, number][0].id


@pytest.mark.parametrize("failure", ["lost-go", "sqlite", "lost-intake"])
def test_accepted_go_survives_another_interruption(tmp_path: Path, monkeypatch, failure) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(1), issue(2, body="Conflicts with: #1"), issue(3)]
    if failure == "sqlite":
        record = feeder._record

        def interrupted(candidate, **values):
            if candidate.issue.key == "1" and "go_comment_id" in values:
                monkeypatch.setattr(feeder, "_record", record)
                raise sqlite3.OperationalError("database is locked")
            record(candidate, **values)

        monkeypatch.setattr(feeder, "_record", interrupted)
    else:
        lose_response(monkeypatch, github, 501, "go")
    assert feeder.feed_once().errors == 1
    expected = {501: ["brief", "go"], 502: ["brief", "go"]}
    assert handoffs(github) == expected
    assert github.pulls[HOME, 502]["head"] == "factory/issue-3"
    github.statuses = {ref(501): OPEN_PULL, ref(502): OPEN_PULL}
    if failure == "lost-intake":
        github.issues[HOME].pop(0)
    else:
        github.fail["labels"] = 1
    for _ in range(3):
        feeder.feed_once()
        assert handoffs(github) == expected
    github.statuses[ref(501)] = CLOSED_PULL
    github.pulls[HOME, 501]["state"] = "closed"
    for _ in range(2):
        feeder.feed_once()
        assert handoffs(github) == {**expected, 503: ["brief", "go"]}
        assert github.pulls[HOME, 503]["head"] == "factory/issue-2"


def test_accepted_go_precedes_higher_priority_retry(tmp_path: Path, monkeypatch) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(1, body="Conflicts with: #2"), issue(2), issue(3)]
    github.fail["labels"] = 1
    lose_response(monkeypatch, github, 502, "go")
    assert feeder.feed_once().errors == 2
    github.statuses = {ref(n): OPEN_PULL for n in (501, 502, 503)}
    for _ in range(3):
        feeder.feed_once()
        assert handoffs(github) == {501: ["brief"], 502: ["brief", "go"], 503: ["brief", "go"]}
    assert rows(tmp_path / "orch.db")["2"]["state"] == "fed"


@pytest.mark.parametrize("failure", ["pull", "labels", "unreadable"])
def test_pre_go_failure_off_intake_releases_conflict(tmp_path: Path, monkeypatch, failure) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3, orch=MIXED_ORCH)
    github.issues[HOME] = [issue(1, body="Conflicts with: #2")]
    github.fail["pull" if failure == "pull" else "labels"] = 1
    assert feeder.feed_once().errors == 1
    github.issues[HOME] = [issue(2), issue(3)]
    github.statuses[ref(501)] = OPEN_PULL
    if failure == "unreadable":
        comments = github.comments
        logs = []
        feeder.log = logs.append
        github.issues["other/app"] = [issue(4, repo="other/app", body="Blocked by #5")]
        github.statuses[ref(5, "other/app")] = OPEN

        def unreadable(repo, number):
            if number == 501:
                raise TimeoutError("cannot read comments")
            return comments(repo, number)

        with monkeypatch.context() as patch:
            patch.setattr(github, "comments", unreadable)
            assert feeder.feed_once().errors == 1
            assert any("cannot read go for owner/app#1" in line for line in logs)
            assert ("other/app", "5", "critical-path-blocker") in flags(tmp_path)
            assert ("other/app", "4", "idle-blocked-ready") in flags(tmp_path)
            assert handoffs(github) == {501: ["brief"], 502: ["brief", "go"]}
            assert github.pulls[HOME, 502]["head"] == "factory/issue-3"
    for _ in range(2):
        feeder.feed_once()
        for key in (2, 3):
            number = github.find_pull(HOME, f"factory/issue-{key}")
            assert number is not None
            assert handoffs(github)[number] == ["brief", "go"]


def test_parked_retry_uses_the_original_brief_after_an_intake_edit(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(1), issue(2, body="Conflicts with: #1")]
    github.fail["labels"] = 1
    assert feeder.feed_once().errors == 1
    github.statuses = {ref(501): OPEN_PULL, ref(502): OPEN_PULL}
    assert feeder.feed_once().blocked == 1
    github.issues[HOME][0] = issue(1, template=False)
    github.statuses[ref(502)] = MERGED
    github.pulls[HOME, 502]["merged"] = True
    feeder.feed_once()
    assert handoffs(github)[501] == ["brief", "go"]


@pytest.mark.parametrize("failure", ["edited-target", "tree_paths", "dir_names"])
def test_parked_retry_skips_feature_map_validation(tmp_path: Path, failure) -> None:
    feeder, github = map_feeder(tmp_path)
    body = "Touches: lib/a.py\n" + journey_ticket("search", "- [ ] qa: Search works.")
    github.issues[HOME] = [issue(1, body=body, template=False), issue(2, body="Touches: lib/a.py")]
    github.fail["labels"] = 1
    assert feeder.feed_once().errors == 1
    github.statuses = {ref(501): OPEN_PULL, ref(502): OPEN_PULL}
    assert feeder.feed_once().blocked == 1
    assert rows(tmp_path / "orch.db")["1"]["state"] == "waiting-blocked"
    github.tree_reads.clear()
    github.dir_reads.clear()
    if failure == "edited-target":
        github.issues[HOME][0] = issue(1, body=body + "Target branch: nonexistent\n", template=False)
    else:
        github.fail[failure] = 1
    github.statuses[ref(502)] = MERGED
    github.pulls[HOME, 502]["merged"] = True
    for _ in range(2):
        report = feeder.feed_once()
        row = rows(tmp_path / "orch.db")["1"]
        assert (report.errors, row["state"], row["base_branch"]) == (0, "fed", "main")
        assert handoffs(github)[501] == ["brief", "go"]
    assert github.tree_reads == github.dir_reads == []


@pytest.mark.parametrize("lost", ["brief", "go"])
def test_off_intake_linear_hold_preserves_gate_sync(tmp_path: Path, monkeypatch, lost) -> None:
    feeder, _, github, linear = make_feeder(tmp_path, orch=LINEAR_ORCH, factory_text=LINEAR_FACTORY_MD)
    a, b = (
        replace(item, body="Touches: lib/x.py\n" + item.body)
        for item in (linear_issue("AUT-1"), linear_issue("AUT-2"))
    )
    stale = linear_issue("AUT-99")
    linear.issues = [a, replace(stale, body="Blocked by #99\n" + stale.body)]
    post = linear.post_linear_comment

    def interrupted(issue_id, body):
        comment_id = post(issue_id, body)
        if parse_comment(body).as_dict()["kind"] == lost:
            raise TimeoutError("lost response")
        return comment_id

    with monkeypatch.context() as patch:
        patch.setattr(linear, "post_linear_comment", interrupted)
        assert feeder.feed_once().errors == 1
    assert [h["kind"] for h in headers(linear.posted[a.linear_id])][-1] == lost
    assert (a.repo, stale.key, "blocker-missing") in flags(tmp_path)
    linear.issues = [b]
    github.statuses = {ref(501, a.repo): OPEN_PULL}
    for _ in range(2):
        report = feeder.feed_once()
        assert (report.errors, report.blocked, flags(tmp_path)) == (0, 1, set())
        assert b.linear_id not in linear.posted
    github.statuses[ref(501, a.repo)] = MERGED
    github.pulls[a.repo, 501]["merged"] = True
    for _ in range(2):
        assert feeder.feed_once().errors == 0
        assert [h["kind"] for h in headers(linear.posted[b.linear_id])] == ["brief", "go"]


def test_linear_retry_respects_an_accepted_go_on_the_issue(tmp_path: Path, monkeypatch) -> None:
    feeder, _, github, linear = make_feeder(tmp_path, orch=LINEAR_ORCH, factory_text=LINEAR_FACTORY_MD)
    a, b = linear_issue("AUT-1"), linear_issue("AUT-2")
    linear.issues = [replace(item, body="Touches: lib/x.py\n" + item.body) for item in (a, b)]
    post = linear.post_linear_comment

    def interrupted(issue_id, body):
        comment_id = post(issue_id, body)
        if issue_id == a.linear_id or parse_comment(body).as_dict()["kind"] == "go":
            raise TimeoutError("lost response")
        return comment_id

    with monkeypatch.context() as patch:
        patch.setattr(linear, "post_linear_comment", interrupted)
        assert feeder.feed_once().errors == 2
    github.statuses = {ref(n, a.repo): OPEN_PULL for n in (501, 502)}
    for _ in range(2):
        feeder.feed_once()
        assert [h["kind"] for h in headers(linear.posted[a.linear_id])] == ["brief"]
        assert [h["kind"] for h in headers(linear.posted[b.linear_id])] == ["brief", "go"]
    assert rows(tmp_path / "orch.db")[b.key]["state"] == "fed"
