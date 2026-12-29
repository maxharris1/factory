from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib.feeder.template import HELD_MARKER
from lib.followups import has_marker
from lib.github_actions import GitHubAdapterError
from lib.handoff import HandoffError, parse_comment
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
        number: [header["kind"] for header in headers(c for c in comments if not has_marker(c.body, HELD_MARKER))]
        for (_, number), comments in github.posted.items()
    }


def held_notes(github: FakeGitHub) -> dict[int, list[str]]:
    found = {
        number: [c.body for c in comments if has_marker(c.body, HELD_MARKER)]
        for (_, number), comments in github.posted.items()
    }
    return {number: notes for number, notes in found.items() if notes}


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


def reject_go(monkeypatch: pytest.MonkeyPatch, github: FakeGitHub, number: int) -> None:
    post = github.post_comment

    def rejected(repo: str, pull: int, body: str) -> str:
        if pull == number and parse_comment(body).as_dict()["kind"] == "go":
            monkeypatch.setattr(github, "post_comment", post)
            raise GitHubAdapterError(f"gh api POST issues/{pull}/comments exited 1")
        return post(repo, pull, body)

    monkeypatch.setattr(github, "post_comment", rejected)


def test_a_failed_go_after_the_brief_resumes_on_the_same_pr_with_one_go(tmp_path: Path, monkeypatch) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(1), issue(2, body="Conflicts with: #1")]
    reject_go(monkeypatch, github, 501)
    assert feeder.feed_once().errors == 1
    assert handoffs(github) == {501: ["brief"]}
    brief_id = github.posted[HOME, 501][0].id
    row = rows(tmp_path / "orch.db")["1"]
    assert (row["pr_number"], row["brief_comment_id"], row["go_comment_id"]) == ("501", brief_id, None)
    github.statuses = {ref(501): OPEN_PULL}
    for _ in range(3):
        assert feeder.feed_once().errors == 0
        assert handoffs(github) == {501: ["brief", "go"]}
    row = rows(tmp_path / "orch.db")["1"]
    assert (row["state"], row["pr_number"], row["brief_comment_id"]) == ("fed", "501", brief_id)
    assert row["go_comment_id"] == github.posted[HOME, 501][1].id
    assert len(github.pulls) == 1


def test_a_lost_brief_response_resumes_after_its_park_on_the_same_pr_with_one_go(
    tmp_path: Path, monkeypatch
) -> None:
    feeder, github = park_first_feed(tmp_path, monkeypatch)
    brief_id = github.posted[HOME, 501][0].id
    row = rows(tmp_path / "orch.db")["1"]
    assert (row["pr_number"], row["brief_comment_id"], row["go_comment_id"]) == ("501", None, None)
    for _ in range(3):
        feeder.feed_once()
        assert handoffs(github) == {501: ["brief"], 502: ["brief", "go"]}
        assert rows(tmp_path / "orch.db")["1"]["state"] == "waiting-blocked"
    github.statuses[ref(502)] = CLOSED_PULL
    github.pulls[HOME, 502]["state"] = "closed"
    for _ in range(2):
        feeder.feed_once()
        assert handoffs(github) == {501: ["brief", "go"], 502: ["brief", "go"]}
    row = rows(tmp_path / "orch.db")["1"]
    assert (row["state"], row["pr_number"], row["brief_comment_id"]) == ("fed", "501", brief_id)
    assert len(github.pulls) == 2


def park_first_feed(tmp_path: Path, monkeypatch):
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(1), issue(2, body="Conflicts with: #1"), issue(3, body="Conflicts with: #1, #2")]
    lose_response(monkeypatch, github, 501, "brief")
    assert feeder.feed_once().errors == 1
    assert held_notes(github) == {}
    github.statuses = {ref(501): OPEN_PULL, ref(502): OPEN_PULL}
    return feeder, github


def test_a_parked_feed_with_a_pr_notes_its_hold_on_the_pr_once(tmp_path: Path, monkeypatch) -> None:
    feeder, github = park_first_feed(tmp_path, monkeypatch)
    feeder.feed_once()
    parked = rows(tmp_path / "orch.db")
    assert parked["1"]["state"] == parked["3"]["state"] == "waiting-blocked"
    notes = held_notes(github)
    assert list(notes) == [501] and len(notes[501]) == 1
    assert parked["1"]["waiting_reason"] in notes[501][0]
    with pytest.raises(HandoffError):
        parse_comment(notes[501][0])
    feeder.feed_once()
    restarted, *_ = make_feeder(tmp_path, box=3, github=github)
    for _ in range(2):
        assert restarted.feed_once().errors == 0
        assert held_notes(github) == notes
    github.statuses[ref(502)] = CLOSED_PULL
    github.pulls[HOME, 502]["state"] = "closed"
    restarted.feed_once()
    assert handoffs(github)[501] == ["brief", "go"]
    assert held_notes(github) == notes


def test_a_failed_held_note_is_retried_and_a_closed_pr_gets_none(tmp_path: Path, monkeypatch) -> None:
    feeder, github = park_first_feed(tmp_path, monkeypatch)
    logs: list[str] = []
    feeder.log = logs.append
    github.pulls[HOME, 501]["state"] = "closed"
    assert feeder.feed_once().errors == 0
    assert held_notes(github) == {}
    github.pulls[HOME, 501]["state"] = "open"
    github.fail["comment"] = 1
    assert feeder.feed_once().errors == 1
    assert any("PR #501 not marked held yet" in line for line in logs)
    assert held_notes(github) == {}
    assert feeder.feed_once().errors == 0
    assert list(held_notes(github)) == [501]


def test_a_feed_held_by_a_refused_harness_notes_its_pr(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(1)]
    github.fail["labels"] = 1
    assert feeder.feed_once().errors == 1
    github.statuses = {ref(501): OPEN_PULL}
    feeder.config = replace(feeder.config, refused_harnesses=("claude",))
    assert feeder.feed_once().blocked == 1
    assert "refused_harnesses" in held_notes(github)[501][0]


def lose_pull_response(monkeypatch: pytest.MonkeyPatch, github: FakeGitHub) -> None:
    open_pull = github.open_draft_pull

    def interrupted(repo: str, **values: str) -> int:
        open_pull(repo, **values)
        monkeypatch.setattr(github, "open_draft_pull", open_pull)
        raise GitHubAdapterError("gh api POST pulls exited 1")

    monkeypatch.setattr(github, "open_draft_pull", interrupted)


def test_a_parked_feed_notes_the_pr_whose_opening_lost_its_response(tmp_path: Path, monkeypatch) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    github.issues[HOME] = [issue(1), issue(2, body="Conflicts with: #1"), issue(3, body="Conflicts with: #2")]
    lose_pull_response(monkeypatch, github)
    assert feeder.feed_once().errors == 1
    row = rows(tmp_path / "orch.db")["1"]
    assert (row["branch"], row["pr_number"]) == ("factory/issue-1", None)
    github.statuses = {ref(502): OPEN_PULL}
    searched: list[str] = []
    find_pull = github.find_pull
    monkeypatch.setattr(github, "find_pull", lambda repo, branch: searched.append(branch) or find_pull(repo, branch))
    for _ in range(2):
        report = feeder.feed_once()
        assert (report.blocked, report.errors) == (2, 0)
        assert list(held_notes(github)) == [501] and len(held_notes(github)[501]) == 1
    assert set(searched) == {"factory/issue-1"}, "a ticket no feed began costs no search"


@pytest.mark.parametrize("recorded", [False, True], ids=["row-has-no-branch", "row-has-the-branch"])
def test_a_feed_that_finds_a_held_pr_notes_it(tmp_path: Path, monkeypatch, recorded) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, box=3)
    first, second = issue(1), issue(2, body="Conflicts with: #501")
    if recorded:
        github.issues[HOME] = [first]
        lose_pull_response(monkeypatch, github)
        assert feeder.feed_once().errors == 1
    else:
        github.branches[HOME, "factory/issue-1"] = "a" * 40
        github.pulls[HOME, 501] = {"head": "factory/issue-1", "base": "main", "title": "t", "body": "", "draft": True}
        github._next_pr = 501
    github.issues[HOME] = [second]
    assert len(feeder.feed_once().fed) == 1
    github.statuses = {ref(502): OPEN_PULL}
    github.issues[HOME] = [first, second]
    for _ in range(2):
        assert feeder.feed_once().blocked == 1
        assert rows(tmp_path / "orch.db")["1"]["pr_number"] is None
        assert list(held_notes(github)) == [501] and len(held_notes(github)[501]) == 1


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
