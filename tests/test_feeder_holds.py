from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

from lib.branch_stack import OpenPull, predecessors, replaces_refs, stack_wait, stacked_pulls
from lib.brief import render_brief
from lib.brief.common import detail_of, facts_of, job_section
from lib.brief.review import review_mode
from lib.dispatcher import CIResult, Comment, Dispatcher, TrackedTicket
from lib.factory_md import FactoryContext, HoldConfig
from lib.feeder.template import HELD_MARKER
from lib.feeder_gates import (
    Progress,
    RefStatus,
    blocker_waits,
    closed_under_open_pull,
    github_ref,
    is_source_issue_closed_reason,
    parse_gate_lines,
    source_issue_closed_reason,
)
from lib.followups import has_marker
from lib.github_actions import GhResult, GitHubAdapterError
from lib.handoff import Handoff, format_comment
from lib.hold import LabelEvent
from lib.intake_live import OPEN_PULL_COMMITS_QUERY, GitHubIntakeClient
from lib.poll_source import LivePollSource
from lib.queue import Job, JobRequest, _job
from lib.update_check import RebaseScope
from tests.test_feeder import (
    LINEAR_FACTORY_MD,
    LINEAR_ORCH,
    GITHUB_ORCH,
    FakeGitHub,
    FakeLinear,
    FeederSource,
    dispatcher_for,
    issue,
    linear_issue,
    make_feeder,
    rows,
)
from tests.test_dispatcher import TRUSTED_LOGINS, FakeGrokDelivery, FakeReviewActions, factory
from tests.test_github_actions import RecordedGh
from tests.test_live_poll import FACTORY, FakeGh, config, linear_transport_for
from tests.test_live_poll import linear_issue as live_linear_issue

HOME = "owner/app"
BRANCH = "factory/issue-205"
STACKED = "factory/issue-108"
A, B, C = "a" * 40, "b" * 40, "c" * 40


def stacked_github() -> FakeGitHub:
    github = FakeGitHub()
    github.issues[HOME] = [issue(205)]
    github.branches[(HOME, BRANCH)] = C
    github.branch_commits[(HOME, BRANCH)] = (A, B, C)
    github.branches[(HOME, STACKED)] = B
    github.branch_commits[(HOME, STACKED)] = (A, B)
    github.pulls[(HOME, 113)] = {"head": STACKED, "base": "main", "title": "t", "body": "", "draft": True}
    return github


def grok_wakes(tmp_path: Path) -> list[dict]:
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        connection.row_factory = sqlite3.Row
        return [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM jobs WHERE recipient = 'grok' AND action = 'blocked'"
            )
        ]


def test_a_branch_carrying_an_open_prs_commits_waits_with_one_wake(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, github=stacked_github())

    first = feeder.feed_once()
    second = feeder.feed_once()

    assert first.fed == () and second.fed == ()
    assert (first.blocked, second.blocked) == (1, 1)
    row = rows(tmp_path / "orch.db")["205"]
    assert row["state"] == "waiting-blocked"
    assert row["waiting_reason"] == f"waiting on #113 (branch {BRANCH} carries its commits)"
    assert [pull["head"] for pull in github.pulls.values()] == [STACKED]
    assert github.posted == {}
    wakes = grok_wakes(tmp_path)
    assert len(wakes) == 1, "one wake however many polls hold it"
    detail = json.loads(wakes[0]["detail"])
    assert detail["pulls"] == [113]
    assert "#113" in detail["detail"] and BRANCH in detail["detail"]


@pytest.mark.parametrize("merged", [True, False])
def test_blocker_merged_or_closed_releases_the_hold_at_intake(tmp_path: Path, merged: bool) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, github=stacked_github())
    map_blocker(queue, 113, "108", state="fed")
    github.filed[HOME, 108] = {"state": "open", "body": "", "labels": ()}
    assert feeder.feed_once().fed == ()
    assert rows(tmp_path / "orch.db")["205"]["state"] == "waiting-blocked"
    assert grok_wakes(tmp_path)[0]["source_comment_id"] == "feeder-stack:205:113"

    github.pulls[HOME, 113].update(merged=merged, state="closed")
    report = feeder.feed_once()

    assert len(report.fed) == 1
    number = int(report.fed[0].ticket_id)
    assert github.pulls[(HOME, number)]["head"] == BRANCH
    assert github.commits == [], "the existing branch is reused, not restarted"
    assert rows(tmp_path / "orch.db")["205"]["state"] == "fed"
    assert len(grok_wakes(tmp_path)) == 1


def test_a_new_stacked_pr_wakes_again(tmp_path: Path) -> None:
    github = stacked_github()
    feeder, _, _, _ = make_feeder(tmp_path, github=github)
    feeder.feed_once()

    github.branches[(HOME, "factory/issue-109")] = A
    github.branch_commits[(HOME, "factory/issue-109")] = (A,)
    github.pulls[(HOME, 114)] = {"head": "factory/issue-109", "base": "main", "title": "t",
                                 "body": "", "draft": True}
    feeder.feed_once()
    feeder.feed_once()

    assert sorted(json.loads(wake["detail"])["pulls"] for wake in grok_wakes(tmp_path)) == [
        [113], [113, 114]
    ]
    assert rows(tmp_path / "orch.db")["205"]["waiting_reason"] == (
        f"waiting on #113, #114 (branch {BRANCH} carries their commits)"
    )


def test_the_tickets_own_pr_on_its_branch_does_not_hold_it(tmp_path: Path) -> None:
    github = FakeGitHub()
    github.issues[HOME] = [issue(205)]
    github.branches[(HOME, BRANCH)] = C
    github.branch_commits[(HOME, BRANCH)] = (A, C)
    github.pulls[(HOME, 77)] = {"head": BRANCH, "base": "main", "title": "t", "body": "", "draft": True}
    feeder, _, _, _ = make_feeder(tmp_path, github=github)

    report = feeder.feed_once()

    assert [ref.ticket_id for ref in report.fed] == ["77"]
    assert grok_wakes(tmp_path) == []


def test_a_new_branch_is_never_read_for_stacked_commits(tmp_path: Path) -> None:
    github = FakeGitHub()
    github.issues[HOME] = [issue(205)]
    feeder, _, _, _ = make_feeder(tmp_path, github=github)

    assert len(feeder.feed_once().fed) == 1
    assert not [call for call in github.calls if call.startswith("ahead:")]


def test_a_linear_branch_carrying_an_open_prs_commits_waits(tmp_path: Path) -> None:
    repo = "acme/linear-app"
    linear = FakeLinear()
    item = linear_issue("AUT-7")
    linear.issues = [item]
    github = FakeGitHub()
    github.branches[(repo, item.branch)] = C
    github.branch_commits[(repo, item.branch)] = (A, C)
    github.branches[(repo, "max/aut-6")] = A
    github.pulls[(repo, 40)] = {"head": "max/aut-6", "base": "dev", "title": "t", "body": "", "draft": True}
    feeder, _, _, _ = make_feeder(tmp_path, orch=LINEAR_ORCH, github=github, linear=linear,
                                  factory_text=LINEAR_FACTORY_MD)

    report = feeder.feed_once()

    assert report.fed == () and report.blocked == 1
    assert rows(tmp_path / "orch.db")["AUT-7"]["waiting_reason"] == (
        f"waiting on #40 (branch {item.branch} carries its commits)"
    )
    assert linear.posted == {}
    assert len(grok_wakes(tmp_path)) == 1


def test_stacked_pulls_skips_the_own_pr_and_sorts() -> None:
    github = stacked_github()
    github.pulls[(HOME, 99)] = {"head": BRANCH, "base": "main", "title": "t", "body": "", "draft": True}
    assert stacked_pulls(github, HOME, "main", BRANCH, own=99) == (113,)
    assert stacked_pulls(github, HOME, "main", BRANCH, own=None) == (99, 113)


def test_stacked_pulls_skips_a_pr_whose_base_already_has_the_commit() -> None:
    github = stacked_github()
    github.branch_commits[(HOME, "release")] = (A, B)
    github.branches[(HOME, "factory/issue-120")] = B
    github.branch_commits[(HOME, "factory/issue-120")] = (A, B)
    github.pulls[(HOME, 120)] = {"head": "factory/issue-120", "base": "release"}
    github.pulls[(HOME, 121)] = {"head": "factory/issue-120", "base": "main"}
    assert stacked_pulls(github, HOME, "main", BRANCH, own=None) == (113, 121)


def test_stack_wait_names_other_repos_in_full() -> None:
    assert stack_wait(HOME, f"branch {BRANCH}", (7,)).reason == f"waiting on #7 (branch {BRANCH} carries its commits)"
    assert stack_wait(HOME, BRANCH, (7, 8)).attention is None


REPO_PATH = "repos/owner/app"
COMPARE = (f"{REPO_PATH}/compare/main...{BRANCH}",)


def ok(value: object) -> GhResult:
    return GhResult(0, json.dumps(value), "")


def test_ahead_commits_reads_the_compare_of_base_and_branch() -> None:
    gh = RecordedGh()
    gh.route(COMPARE, ok({"total_commits": 2, "commits": [{"sha": A}, {"sha": B}]}))
    assert GitHubIntakeClient(gh).ahead_commits(HOME, "main", BRANCH) == (A, B)


def test_ahead_commits_refuses_a_partial_list() -> None:
    gh = RecordedGh()
    gh.route(COMPARE, ok({"total_commits": 300, "commits": [{"sha": A}]}))
    with pytest.raises(GitHubAdapterError, match="300 commits"):
        GitHubIntakeClient(gh).ahead_commits(HOME, "main", BRANCH)


OPEN_PULLS = (
    "graphql", "-f", f"query={OPEN_PULL_COMMITS_QUERY}", "-f", "owner=owner", "-f", "name=app",
)
D = "d" * 40


def commit_page(commits, *, total: int | None = None) -> dict:
    return {
        "totalCount": len(commits) if total is None else total,
        "nodes": [{"commit": {"oid": sha}} for sha in commits],
    }


def open_pull(number: int, commits, *, base: str = "main", head: str = D, total: int | None = None):
    return {
        "number": number, "baseRefName": base, "headRefName": f"branch-{number}", "headRefOid": head,
        "commits": commit_page(commits, total=total),
    }


def open_pulls_page(*pulls: dict, cursor: str | None = None) -> GhResult:
    return ok({"data": {"repository": {"pullRequests": {
        "nodes": list(pulls),
        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
    }}}})


def ahead_of_main(tip: str, shas) -> tuple[tuple[str, ...], GhResult]:
    return (
        (f"{REPO_PATH}/compare/main...{tip}",),
        ok({"total_commits": len(shas), "commits": [{"sha": sha} for sha in shas]}),
    )


def shas_from(start: int, count: int) -> list[str]:
    return [f"{index:040x}" for index in range(start, start + count)]


def compare_page(base: str, head: str, page: int) -> tuple[str, ...]:
    return (f"{REPO_PATH}/compare/{base}...{head}?per_page=250&page={page}",)


def compared(shas, total: object) -> GhResult:
    return ok({"total_commits": total, "commits": [{"sha": sha} for sha in shas]})


@pytest.mark.parametrize("n", [1, 50, 101, 201])
def test_a_ready_costs_two_reads_however_long_it_and_its_own_pr_are(n: int) -> None:
    ahead = shas_from(1, n)
    tip, shared = ahead[-1], ahead[min(17, n) - 1]
    gh = RecordedGh()
    gh.route(*ahead_of_main(tip, ahead))
    gh.route(OPEN_PULLS, open_pulls_page(
        open_pull(113, ahead[:100], head=tip, total=n),
        open_pull(114, [B, shared], head=B),
        open_pull(115, [C], head=C),
    ))

    assert stacked_pulls(GitHubIntakeClient(gh), HOME, "main", tip, own=113) == (114,)
    assert len(gh.calls) == 2


def test_only_a_pr_from_the_repo_itself_makes_a_stack() -> None:
    gh = RecordedGh()
    gh.route(*ahead_of_main(D, [A, D]))
    gh.route(OPEN_PULLS, open_pulls_page(
        {**open_pull(113, [A], head=A), "isCrossRepository": False},
        {**open_pull(114, [A, B], head=B), "isCrossRepository": True},
    ))

    assert stacked_pulls(GitHubIntakeClient(gh), HOME, "main", D, own=None) == (113,)
    assert "isCrossRepository" in OPEN_PULL_COMMITS_QUERY


def test_a_branch_with_nothing_ahead_never_reads_the_open_prs() -> None:
    gh = RecordedGh()
    gh.route(*ahead_of_main(D, []))

    assert stacked_pulls(GitHubIntakeClient(gh), HOME, "main", D, own=None) == ()
    assert len(gh.calls) == 1


def test_open_pull_commits_reads_every_page_of_open_prs() -> None:
    gh = RecordedGh()
    gh.route(OPEN_PULLS, open_pulls_page(open_pull(113, [A, B], head=B), cursor="p1"))
    gh.route((*OPEN_PULLS, "-f", "after=p1"), open_pulls_page(
        open_pull(114, [C], base=RELEASE, head=C, total=300),
    ))

    pulls = GitHubIntakeClient(gh).open_pull_commits(HOME)

    assert pulls == {
        113: OpenPull(commits=frozenset({A, B}), complete=True, base="main", head=B, branch="branch-113"),
        114: OpenPull(commits=frozenset({C}), complete=False, base=RELEASE, head=C, branch="branch-114"),
    }
    assert any("pullRequests(states: OPEN" in arg for arg in gh.calls[0])


@pytest.mark.parametrize(
    "answer",
    [
        GhResult(0, "not json", ""),
        ok({}),
        ok({"data": {"repository": None}}),
        ok({"data": {"repository": {}}}),
        ok({"errors": [{"message": "x"}], "data": {"repository": {"pullRequests": {
            "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}),
        open_pulls_page(open_pull(113, ["abc"])),
        open_pulls_page(open_pull(113, [A], head="abc")),
        open_pulls_page(open_pull(113, [A], base="-x")),
        open_pulls_page(open_pull(True, [A])),
        open_pulls_page(open_pull(113, [A], total=0)),
        ok({"data": {"repository": {"pullRequests": {
            "nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": None}}}}}),
    ],
)
def test_open_pull_commits_refuses_an_unreadable_answer(answer: GhResult) -> None:
    gh = RecordedGh()
    gh.route(OPEN_PULLS, answer)
    with pytest.raises(GitHubAdapterError):
        GitHubIntakeClient(gh).open_pull_commits(HOME)


def test_open_pull_commits_past_the_page_cap_fails() -> None:
    gh = RecordedGh()
    gh.route(OPEN_PULLS, open_pulls_page(open_pull(113, [A]), cursor="p1"))
    gh.route((*OPEN_PULLS, "-f", "after=p1"), open_pulls_page(open_pull(114, [B]), cursor="p1"))
    with pytest.raises(GitHubAdapterError, match="page cap"):
        GitHubIntakeClient(gh).open_pull_commits(HOME)


def test_pull_commits_reads_every_compare_page_once() -> None:
    theirs = shas_from(1001, 300)
    gh = RecordedGh()
    gh.route(compare_page("main", D, 1), compared(theirs[:250], 300))
    gh.route(compare_page("main", D, 2), compared(theirs[250:], 300))
    client = GitHubIntakeClient(gh)

    assert client.pull_commits(HOME, "main", D) == frozenset(theirs)
    assert client.pull_commits(HOME, "main", D) == frozenset(theirs)
    assert gh.keys() == [compare_page("main", D, 1), compare_page("main", D, 2)]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (compared(shas_from(1, 200), 300), compared(shas_from(201, 100), 300)),
        (compared(shas_from(1, 250), 300), compared([], 300)),
        (compared(shas_from(1, 250), 300), compared([*shas_from(251, 49), "abc"], 300)),
        (compared(shas_from(1, 250), 300), compared(shas_from(251, 50), 301)),
        (compared(shas_from(1, 250), 300), compared(shas_from(1, 50), 300)),
        (ok({"commits": []}), compared([], 0)),
        (compared([A], True), compared([], 0)),
        (ok([]), compared([], 0)),
    ],
    ids=["short", "empty", "bad-sha", "total-changed", "repeated", "no-total", "bool-total", "not-a-dict"],
)
def test_pull_commits_refuses_an_unreadable_compare(first: GhResult, second: GhResult) -> None:
    gh = RecordedGh()
    gh.route(compare_page("main", D, 1), first)
    gh.route(compare_page("main", D, 2), second)
    with pytest.raises(GitHubAdapterError):
        GitHubIntakeClient(gh).pull_commits(HOME, "main", D)


def test_pull_commits_past_the_page_cap_fails() -> None:
    gh = RecordedGh()
    gh.route(compare_page("main", D, 1), compared(shas_from(1, 250), 10_001))
    with pytest.raises(GitHubAdapterError, match="page cap"):
        GitHubIntakeClient(gh).pull_commits(HOME, "main", D)
    assert len(gh.calls) == 1


def test_a_retry_rereads_only_the_compare_page_that_failed() -> None:
    theirs = shas_from(1001, 300)
    gh = RecordedGh()
    compare, answer = ahead_of_main(D, [theirs[270], D])
    gh.route(compare, answer)
    gh.route(OPEN_PULLS, open_pulls_page(open_pull(114, theirs[:100], head=theirs[-1], total=300)))
    first, second = compare_page("main", theirs[-1], 1), compare_page("main", theirs[-1], 2)
    gh.route(first, compared(theirs[:250], 300))
    gh.route(second, GhResult(1, "", "HTTP 502"), compared(theirs[250:], 300))
    client = GitHubIntakeClient(gh)
    client.clock = lambda: 1000.0

    with pytest.raises(GitHubAdapterError):
        stacked_pulls(client, HOME, "main", D, own=None)
    assert stacked_pulls(client, HOME, "main", D, own=None) == (114,)
    assert [gh.count(key) for key in (OPEN_PULLS, first, second)] == [1, 1, 2]


def test_compare_pages_are_reread_after_a_minute() -> None:
    gh = RecordedGh()
    gh.route(compare_page("main", D, 1), compared([A], 1))
    client = GitHubIntakeClient(gh)
    now = [1000.0]
    client.clock = lambda: now[0]

    for step in (0, 59, 2):
        now[0] += step
        assert client.pull_commits(HOME, "main", D) == frozenset({A})
    assert gh.count(compare_page("main", D, 1)) == 2


def test_a_retry_rereads_only_the_open_pr_page_that_failed() -> None:
    gh = RecordedGh()
    compare, answer = ahead_of_main(D, [B])
    gh.route(compare, answer)
    gh.route(OPEN_PULLS, open_pulls_page(open_pull(113, [A], head=A), cursor="p1"))
    later = (*OPEN_PULLS, "-f", "after=p1")
    gh.route(later, GhResult(1, "", "HTTP 502"), open_pulls_page(open_pull(114, [B], head=B)))
    client = GitHubIntakeClient(gh)
    client.clock = lambda: 1000.0

    with pytest.raises(GitHubAdapterError):
        stacked_pulls(client, HOME, "main", D, own=None)
    assert stacked_pulls(client, HOME, "main", D, own=None) == (114,)
    assert (gh.count(OPEN_PULLS), gh.count(later)) == (1, 2)


def test_a_failed_open_pr_read_keeps_nothing() -> None:
    gh = RecordedGh()
    compare, ahead = ahead_of_main(D, [A, B])
    gh.route(compare, ahead)
    gh.route(OPEN_PULLS, GhResult(1, "", "HTTP 502"), open_pulls_page(open_pull(113, [B], head=B)))
    client = GitHubIntakeClient(gh)

    with pytest.raises(GitHubAdapterError):
        stacked_pulls(client, HOME, "main", D, own=None)
    assert stacked_pulls(client, HOME, "main", D, own=None) == (113,)
    assert gh.keys() == [compare, OPEN_PULLS, compare, OPEN_PULLS]


def test_the_open_prs_are_reread_after_a_minute() -> None:
    gh = RecordedGh()
    compare, ahead = ahead_of_main(D, [A])
    gh.route(compare, ahead)
    gh.route(OPEN_PULLS, open_pulls_page(open_pull(113, [A], head=A)))
    client = GitHubIntakeClient(gh)
    now = [1000.0]
    client.clock = lambda: now[0]

    assert stacked_pulls(client, HOME, "main", D, own=None) == (113,)
    now[0] += 59
    assert stacked_pulls(client, HOME, "main", D, own=None) == (113,)
    assert gh.count(OPEN_PULLS) == 1
    now[0] += 2
    assert stacked_pulls(client, HOME, "main", D, own=None) == (113,)
    assert (gh.count(compare), gh.count(OPEN_PULLS)) == (3, 2)


def git(root: Path, *args: str, stdin: str = "", stamp: int = 1_000_000_000) -> str:
    identity = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test",
                "GIT_AUTHOR_DATE": f"@{stamp} +0000", "GIT_COMMITTER_DATE": f"@{stamp} +0000"}
    return subprocess.run(
        ["git", "-C", str(root), *args], input=stdin, text=True, capture_output=True, check=True,
        env={"PATH": os.environ["PATH"], "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1", **identity},
    ).stdout.strip()


def criss_cross(root: Path) -> dict[str, str]:
    git(root, "init", "-q")
    tree = git(root, "mktree")
    stamps = iter(range(1_000_000_000, 1_000_001_000))

    def commit(message: str, *parents: str) -> str:
        flags = [arg for parent in parents for arg in ("-p", parent)]
        return git(root, "commit-tree", tree, *flags, stdin=message, stamp=next(stamps))

    root_commit = commit("root")
    theirs = root_commit
    for index in range(120):
        theirs = commit(f"their own {index}", theirs)
    shared = commit("unmerged shared", root_commit)
    main = commit("main", root_commit)
    tip = commit("ours merges main and shared", main, shared)
    merged_main = commit("theirs merges main", theirs, main)
    head = commit("theirs merges shared", merged_main, shared)
    git(root, "update-ref", "refs/heads/main", main)
    return {"main": main, "shared": shared, "tip": tip, "merged_main": merged_main, "head": head}


class GitReads:
    def __init__(self, root: Path, base: str, head: str) -> None:
        self.root = root
        listed = git(root, "rev-list", "--reverse", f"{base}..{head}").split()
        self.pull = OpenPull(frozenset(listed[:100]), len(listed) <= 100, base, head, "branch-113")

    def ahead_commits(self, repo: str, base: str, tip: str) -> list[str]:
        return git(self.root, "rev-list", f"{base}..{tip}").split()

    def open_pull_commits(self, repo: str) -> dict[int, OpenPull]:
        return {113: self.pull}

    def pull_commits(self, repo: str, base: str, head: str) -> list[str]:
        return git(self.root, "rev-list", f"{base}..{head}").split()


def test_a_long_pr_with_two_merge_bases_carrying_our_commit_holds(tmp_path: Path) -> None:
    graph = criss_cross(tmp_path)
    reads = GitReads(tmp_path, graph["main"], graph["head"])
    assert len(git(tmp_path, "merge-base", "--all", graph["tip"], graph["head"]).split()) == 2
    assert not reads.pull.complete and graph["shared"] not in reads.pull.commits

    assert stacked_pulls(reads, HOME, "main", graph["tip"], own=None) == (113,)


def test_a_long_pr_carrying_none_of_our_commits_does_not_hold(tmp_path: Path) -> None:
    graph = criss_cross(tmp_path)
    reads = GitReads(tmp_path, graph["main"], graph["merged_main"])
    assert not reads.pull.complete

    assert stacked_pulls(reads, HOME, "main", graph["tip"], own=None) == ()


@pytest.mark.parametrize(
    ("line", "numbers"),
    [
        ("Depends on: #4", {4}),
        ("Depends on #4 and owner/app#5", {4, 5}),
        ("**Depends on:** #156 (merged). T22a (#204) dropped", {156, 204}),
        ("- depends ON: https://github.com/owner/app/pull/9", {9}),
        ("Depends on: none", set()),
    ],
)
def test_depends_on_parses_as_a_blocker(line: str, numbers: set[int]) -> None:
    assert parse_gate_lines(line, HOME).blocked_by == {github_ref(HOME, n) for n in numbers}


def test_depends_on_in_fenced_code_or_prose_is_not_a_gate() -> None:
    body = "```\nDepends on: #4\n```\nThis depends on: #5\n"
    assert not parse_gate_lines(body, HOME)


def test_depends_on_and_blocked_by_share_one_blocker_graph() -> None:
    gated = {
        github_ref(HOME, 1): parse_gate_lines("Depends on: #2", HOME),
        github_ref(HOME, 2): parse_gate_lines("Blocked by #1", HOME),
    }
    waits = blocker_waits(gated, {})
    assert {wait.attention for wait in waits.values()} == {"blocker-cycle"}


def depends_issue(number: int, on: int):
    body = (
        "Fix the thing.\n\nRisk: low\nPlan first: no\n"
        f"Depends on: #{on}\n\n## Acceptance criteria\n\n- [ ] It works.\n"
    )
    return issue(number, body=body, template=False)


def test_depends_on_waits_then_feeds_after_the_merge(tmp_path: Path) -> None:
    github = FakeGitHub()
    github.issues[HOME] = [depends_issue(205, 156)]
    github.statuses[github_ref(HOME, 156)] = RefStatus(Progress.OPEN)
    feeder, _, _, _ = make_feeder(tmp_path, github=github)

    held = feeder.feed_once()
    assert held.fed == () and held.blocked == 1
    assert rows(tmp_path / "orch.db")["205"]["waiting_reason"] == "waiting on #156"

    github.statuses[github_ref(HOME, 156)] = RefStatus(Progress.DONE)
    assert len(feeder.feed_once().fed) == 1


def stack_onto(github: FakeGitHub, branch: str, number: int = 113) -> None:
    github.branches[(HOME, STACKED)] = B
    github.branch_commits[(HOME, STACKED)] = (B,)
    github.pulls[(HOME, number)] = {"head": STACKED, "base": "main", "title": "t", "body": "",
                                    "draft": True}
    github.branch_commits[(HOME, branch)] = (B, C)


def test_a_resumed_intake_rechecks_the_recorded_branch(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(205)]
    github.fail["labels"] = 1
    assert feeder.feed_once().errors == 1
    saved = rows(tmp_path / "orch.db")["205"]
    assert (saved["state"], saved["pr_number"]) == ("error", "501")

    stack_onto(github, BRANCH)
    github.posted.clear()
    report = feeder.feed_once()

    assert report.fed == () and report.blocked == 1
    assert rows(tmp_path / "orch.db")["205"]["state"] == "waiting-blocked"
    [note] = github.posted.pop((HOME, 501))
    assert has_marker(note.body, HELD_MARKER) and "waiting on #113" in note.body
    assert github.posted == {}, "no brief or go while the branch carries #113"
    assert [json.loads(wake["detail"])["pulls"] for wake in grok_wakes(tmp_path)] == [[113]]


def test_a_found_pull_whose_branch_is_stacked_is_noted(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(205)]
    github.branches[(HOME, BRANCH)] = C
    github.pulls[(HOME, 501)] = {"head": BRANCH, "base": "main", "title": "t", "body": "", "draft": True}
    stack_onto(github, BRANCH)

    assert feeder.feed_once().blocked == 1

    assert rows(tmp_path / "orch.db")["205"]["pr_number"] is None
    assert list(github.posted) == [(HOME, 501)]
    [note] = github.posted[HOME, 501]
    assert has_marker(note.body, HELD_MARKER) and "waiting on #113" in note.body


class HeadSource(FeederSource):
    def _ticket(self, ref):
        ticket = super()._ticket(ref)
        if ticket is None:
            return None
        head = self.github_fake.branches[(HOME, BRANCH)]
        return replace(ticket, current_head=head, ci={head: CIResult("success")})


def build_ready(tmp_path: Path):
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(205)]
    source = HeadSource(github)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    dispatcher.poll_once(source)
    build = queue.claim("claude")
    assert build is not None and build.request.action == "build"
    github.branches[(HOME, BRANCH)] = C
    stack_onto(github, BRANCH)
    ready = format_comment(Handoff(
        fields=(("kind", "ready"), ("from", "claude-bot"), ("role", "builder"), ("head", C)),
        body="Ready.",
    ))
    github.posted[(HOME, 501)].append(
        Comment(id="10001", author="maxharris1", body=ready, created_at=10001.0)
    )
    queue.finish(build.id, owner="claude", handoff_comment_id="10001")
    return dispatcher, queue, github, source


def reviews(queue) -> list:
    return [job for job in queue.outstanding() if job.request.action == "review"]


def map_blocker(queue, pr: int, issue: str, tracker: str = "github", state: str = "abandoned") -> None:
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk,"
            " issue_created_at, pr_number, first_seen_at, seen_at)"
            " VALUES (?, ?, ?, 't', 'claude', ?, 'low', 1, ?, 1, 1)",
            (HOME, issue, tracker, state, str(pr)),
        )


@pytest.mark.parametrize("sources", [
    [("open", "reopened")],
    [("open", "not_planned")],
    [("closed", "completed")],
    [("closed", None)],
    [],
    [("closed", "not_planned"), ("open", None)],
], ids=["reopened", "stale-reason", "completed", "unknown", "missing", "mixed"])
def test_reopened_completed_or_missing_blocker_issue_keeps_generic_hold(tmp_path: Path, sources) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, github=stacked_github())
    for number, (state, reason) in enumerate(sources, start=108):
        map_blocker(queue, 113, str(number))
        github.filed[HOME, number] = {"state": state, "reason": reason, "body": ""}

    assert feeder.feed_once().blocked == 1
    assert [call for call in github.calls if call.startswith("issue-record:")] == [
        f"issue-record:{HOME}#{number}" for number in range(108, 108 + len(sources))
    ]
    assert rows(tmp_path / "orch.db")["205"]["waiting_reason"] == (
        f"waiting on #113 (branch {BRANCH} carries its commits)"
    )
    [wake] = grok_wakes(tmp_path)
    assert wake["source_comment_id"] == "feeder-stack:205:113"
    assert "it feeds once that merges." in json.loads(wake["detail"])["detail"]


def test_unreadable_blocker_issue_keeps_generic_hold_until_confirmed(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, github=stacked_github())
    map_blocker(queue, 113, "108")
    github.filed[HOME, 108] = {"state": "closed", "reason": "not_planned", "body": ""}
    read = github.issue_record

    def unavailable(repo, number):
        raise GitHubAdapterError("issue read failed")

    github.issue_record = unavailable
    assert feeder.feed_once().blocked == 1
    [wake] = grok_wakes(tmp_path)
    assert wake["source_comment_id"] == "feeder-stack:205:113"

    github.issue_record = read
    assert feeder.feed_once().blocked == 1
    assert {wake["source_comment_id"] for wake in grok_wakes(tmp_path)} == {
        "feeder-stack:205:113", "feeder-stack-abandoned:205:113:decision",
    }


def test_abandoned_blocker_wake_on_first_poll_then_reopened_issue(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, github=stacked_github())
    map_blocker(queue, 113, "108")
    github.filed[HOME, 108] = {"state": "closed", "reason": "not_planned", "body": ""}
    assert feeder.feed_once().blocked == 1
    [wake] = grok_wakes(tmp_path)
    assert wake["source_comment_id"] == "feeder-stack-abandoned:205:113:decision"

    github.filed[HOME, 108].update(state="open", reason="reopened")
    assert feeder.feed_once().blocked == 1
    assert {wake["source_comment_id"] for wake in grok_wakes(tmp_path)} == {
        "feeder-stack:205:113", "feeder-stack-abandoned:205:113:decision",
    }


@pytest.mark.parametrize("tracker,key,mixed", [
    ("linear", "AUT-7", False), ("linear", "108", True), ("github", "0", True), ("github", "invalid", True),
])
def test_abandoned_linear_ticket_or_invalid_mapping_skips_issue_read(
    tmp_path: Path, tracker: str, key: str, mixed: bool,
) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, github=stacked_github())
    map_blocker(queue, 113, key, tracker)
    if mixed:
        map_blocker(queue, 113, "107")
        github.filed[HOME, 107] = {"state": "closed", "reason": "not_planned", "body": ""}

    assert feeder.feed_once().blocked == 1
    assert not any(call.startswith("issue-record:") for call in github.calls)
    [wake] = grok_wakes(tmp_path)
    assert wake["source_comment_id"] == "feeder-stack:205:113"


@pytest.mark.parametrize("stage", ["intake", "review"])
@pytest.mark.parametrize("mixed", [False, True])
def test_abandoned_blocker_wake_is_distinct_sent_once_and_after_a_generic_wake(
    tmp_path: Path, stage: str, mixed: bool,
) -> None:
    if stage == "review":
        dispatcher, queue, github, source = build_ready(tmp_path)
        ticket = "501"

        def poll_held():
            dispatcher.poll_once(source)
            assert reviews(queue) == []
    else:
        feeder, queue, github, _ = make_feeder(tmp_path, github=stacked_github())
        dispatcher = dispatcher_for(tmp_path, queue)
        ticket = "205"

        def poll_held():
            assert feeder.feed_once().blocked == 1
            dispatcher._deliver_grok_jobs(set())

    github.branches[HOME, "other"] = B
    github.pulls[HOME, 982] = dict(github.pulls[HOME, 113], head="other")
    for pr, number in [(113, 925), (113, 926), (982, 980)]:
        map_blocker(queue, pr, str(number), state="done" if pr == 982 else "abandoned")
        github.filed[HOME, number] = {"state": "open", "body": "", "labels": ()}

    poll_held()
    delivery = dispatcher.grok_delivery
    [generic] = delivery.jobs
    assert generic.request.source_comment_id == f"feeder-stack:{ticket}:113,982"
    assert generic.dedupe_key == f"feeder-stack:{HOME}:{ticket}:113,982"
    for number in ([925, 926] if mixed else [925, 926, 980]):
        github.filed[HOME, number].update(state="closed", reason="not_planned")
    poll_held()
    if mixed:
        github.pulls[HOME, 982]["state"] = "closed"
    poll_held()

    assert len(grok_wakes(tmp_path)) == len(delivery.jobs) == len(set(delivery.logical_keys)) == 2
    wake = delivery.jobs[1]
    abandoned = "113" if mixed else "113,982"
    assert wake.request.source_comment_id == f"feeder-stack-abandoned:{ticket}:{abandoned}:decision"
    assert wake.dedupe_key == f"feeder-stack-abandoned:{HOME}:{ticket}:{abandoned}:decision"
    detail = json.loads(wake.request.detail)
    assert detail["pulls"] == [113, 982]
    assert detail["outcome"] == "decision"
    assert detail["active"] == ([982] if mixed else [])
    expected = [{"pr": 113, "issues": [925, 926]}]
    if not mixed:
        expected.append({"pr": 982, "issues": [980]})
    assert detail["abandoned"] == expected
    message = detail["detail"]
    assert "#113 (issues #925, #926)" in message
    assert ("Still blocked by #982" if mixed else "#982 (issue #980)") in message
    assert "not_planned" in message and "will not merge" in message
    assert message.endswith("A decision is needed.")


@pytest.mark.parametrize("body,refs", [
    ("Finish it. This replaces #925, whose review ran out.", (925,)),
    ("- **Replaces:** #925, PR #939 and issue #980.", (925, 939, 980)),
    ("This replaces\n#925.", (925,)),
    ("> This replaces #925\nstill quoted", ()),
    ("```\nThis replaces #925\n```", ()),
    ("Example:\n\n    This replaces #925", ()),
    ("Write `replaces #925` here.", ()),
    ("replaces `x` #925", ()),
    ("<!-- replaces #925 --> Fix <!-- replaces #926 --> it.", ()),
    ("~~This replaces #925~~", ()),
    ("This replaces acme/other#925.", ()),
    ("This replaces [#925](https://github.com/acme/other/issues/925).", ()),
    ("PR #1008 replaces #982.", ()),
    ("#1008 (issue #1007) now replaces #982.", ()),
    ("Split from #977. This replaces #925.", (925,)),
    ("See #925. The form replaces the old one (#926).", ()),
    ("PR [#1234](https://github.com/owner/app/pull/1234) replaces #980.", ()),
    ("PR #1234\nreplaces #980.", ()),
    ("PR #1234  \nreplaces #980.", ()),
    ("Example: PR #1234\nreplaces #980.", ()),
    ("PR #1234 fixes the form; replaces #980.", ()),
    ("`old-form` replaces #980.", ()),
    ("The old branch replaces #980.", ()),
    ("The PR that fixes this replaces #980.", ()),
    ("PR #1234 is stale. It replaces #980.", ()),
    ("- PR #1234\n  - replaces #980", ()),
    ("This no longer replaces #980.", ()),
    ("This ticket (#1234) replaces #980.", ()),
    ("This replaces #980's tests.", ()),
    ("This ticket (#1007) replaces #980.", (980,)),
    ("Issue #1007 replaces #980.", (980,)),
    ("Finish the form; this replaces #925.", (925,)),
    ("Depends on: #924\nReplaces: #925, #980\nTouches: lib/x.py", (925, 980)),
    ("This replaces #925, and #980 is unrelated.", (925,)),
    ("This replaces #925 and\n#980 stays open.", (925,)),
    ("This replaces #925, and #980, which is unrelated, stays open.", (925,)),
    ("This replaces #62 and the run sheet in #63.", (62,)),
    ("This replaces #925 and #980, whose reviews ran out.", (925, 980)),
    ("This ticket replaces #464, #757, and #308. Each holds the original.", (464, 757, 308)),
    ("This replaces #925 and #980 (both abandoned).", (925, 980)),
    ("This replaces #925 and #980 (both abandoned. See #1234).", (925, 980)),
    ("This replaces #925 (old form (v1)) and #980 [new form].", (925, 980)),
    ("This replaces #925 — the old form — and #980 — the new one.", (925, 980)),
    ("This replaces #925 and #980 - both abandoned - because reviews ran out.", (925, 980)),
    ("This replaces #925, whose review ran out, and #980.", (925, 980)),
    ("This replaces #925 and #980, both abandoned, because reviews ran out.", (925, 980)),
    ("This replaces #925 and #980, and the form now lines up.", (925, 980)),
    ("This replaces #925 and #980, and #1234 (unrelated) was abandoned separately.", (925, 980)),
    ("This replaces #1234, and #980 — an unrelated issue — was abandoned separately.", (1234,)),
    ("This replaces #1234, and #980 -- an unrelated issue -- was abandoned separately.", (1234,)),
    ("This replaces #1234, and #980 – an unrelated issue — was abandoned separately.", (1234,)),
    ("This replaces #1234, and #980 (an unrelated issue) was abandoned separately.", (1234,)),
    ("This replaces #1234, and #980 (unrelated. See #925) was abandoned separately.", (1234,)),
    ("This replaces #1234, and #980, an unrelated issue, was abandoned separately.", (1234,)),
    ("This replaces #1234 (old form), and #980 (unrelated) — see #925 — stays open.", (1234,)),
    ("This replaces #1234, which needed #925, and #980.", (1234,)),
    ("This replaces #925 (not #980).", (925,)),
    ("This replaces #1234, and #980, an unrelated issue, now needs review.", (1234,)),
    ("This replaces #1234 and #980, an unrelated issue, now needs review.", (1234,)),
    ("This replaces #1234, and #980 (an unrelated issue), now needs review.", (1234,)),
    ("This replaces #1234, and #980, now needs review.", (1234,)),
    ("This replaces #1234, and #980 — an unrelated issue, now needs review.", (1234,)),
    ("This replaces #1234, and #980, an unrelated issue — now needs review.", (1234,)),
    ("This replaces #1234, and #980, an unrelated issue, as of today needs review.", (1234,)),
    ("This replaces #1234, and #980, an unrelated issue, and its tests need review.", (1234,)),
    ("This replaces #1234, and #980 (unrelated), and its tests need review.", (1234,)),
    ("This replaces #1234, and #980, because #925 was late, needs review.", (1234,)),
    ("This replaces #464, #757, and #980, an unrelated issue, now needs review.", (464, 757)),
    ("This replaces #925 and #980, now closed.", (925, 980)),
    ("This replaces #925, now closed, and #980.", (925, 980)),
    ("This replaces #925 and #980, both abandoned, and the form now lines up.", (925, 980)),
    ("This replaces #925 and #980, both abandoned, since their reviews ran out.", (925, 980)),
    ("This replaces #464, #757, and #308 (all abandoned), because reviews ran out.", (464, 757, 308)),
    ("This replaces #925, and #980, both abandoned.", (925, 980)),
])
def test_replaces_refs_reads_only_what_the_ticket_itself_replaces(body: str, refs: tuple[int, ...]) -> None:
    assert replaces_refs(body, 1007) == refs


def test_predecessors_walks_replaces_and_split_chain() -> None:
    bodies = {
        1007: "This replaces #980.",
        980: "Split from #977 (plan x).",
        977: "This replaces PR #939.",
        925: "This replaces #1007 and #900.",
    }
    failed = []

    def walk(start: int, **kwargs) -> frozenset[int]:
        failed.clear()
        return predecessors(
            start, bodies.__getitem__, kwargs.pop("split", {}).get,
            lambda number: {939: (925,)}.get(number, ()),
            lambda number, exc: failed.append(number), **kwargs,
        )

    assert walk(1007) == {980, 939, 925, 900}, "the split parent #977 is not itself replaced"
    assert failed == [900], "a mapped PR is never read as an issue"
    assert walk(1007, max_depth=1) == {980}
    del bodies[980]
    assert walk(1007) == {980} and failed == [980]
    assert walk(1007, split={980: 977}) == {980, 939, 925, 900}


def pr_1008_carrying_abandoned_982_and_939(
    tmp_path: Path, *, body: str = "This replaces #980.", author: str = "maxharris1",
):
    feeder, queue, github, _ = make_feeder(tmp_path)
    for pr, number, commits in [(939, 925, (A,)), (982, 980, (A, B)), (1008, 1007, (A, B, C))]:
        branch = f"factory/issue-{number}"
        github.branches[HOME, branch] = commits[-1]
        github.branch_commits[HOME, branch] = commits
        github.pulls[HOME, pr] = {"head": branch, "base": "main"}
        map_blocker(queue, pr, str(number), state="fed" if pr == 1008 else "abandoned")
    abandoned = {"state": "closed", "reason": "not_planned"}
    github.filed.update({
        (HOME, 925): {**abandoned, "body": ""},
        (HOME, 977): {**abandoned, "body": "This replaces #925, whose review ran out."},
        (HOME, 980): {**abandoned, "body": "Split from #977 (plan x)."},
        (HOME, 1007): {"state": "open", "body": body, "author": author},
    })
    ticket = TrackedTicket(
        repo=HOME, ticket_id="1008", factory=factory(), pr_number="1008", current_head=C,
        comments=(ready_for(C),), ci={C: CIResult("success")}, risk="low", ready_starts_review=True,
    )
    return feeder, queue, github, ticket


class RecoverHook:
    def __init__(self, queued: bool = True) -> None:
        self.queued = queued
        self.calls: list[list[int]] = []

    def __call__(self, blockers) -> bool:
        self.calls.append([blocker.pr for blocker in blockers])
        return self.queued


def assert_held_for_a_decision(tmp_path: Path, feeder, queue, ticket, hook: RecoverHook, stack: str) -> dict:
    check = feeder.review_base_unless_stacked
    assert check(ticket, C, recover=hook) is None
    feeder.review_base_unless_stacked = partial(check, recover=hook)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    on_ready, outcomes = dispatcher._t2, []
    dispatcher._t2 = lambda *args: outcomes.append(on_ready(*args)) or outcomes[-1]
    dispatcher.process(ticket)
    assert outcomes == [(False, "stacked-held")]
    assert reviews(queue) == []
    [wake] = grok_wakes(tmp_path)
    assert wake["source_comment_id"] == f"feeder-stack-abandoned:1008:{stack}:decision"
    detail = json.loads(wake["detail"])
    assert detail["outcome"] == "decision" and detail["detail"].endswith(" A decision is needed.")
    return detail


@pytest.mark.parametrize("body", [
    "This ticket (#1007) replaces #980.",
    "This replaces #925 and #980 (both abandoned).",
    "Fix form spacing.\n\nSplit from #1009 (plan x).",
], ids=["names-itself", "list-then-aside", "visible-split"])
def test_visible_lineage_in_the_ticket_is_recoverable(tmp_path: Path, body: str) -> None:
    feeder, _, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path, body=body)
    github.filed[HOME, 1009] = {"state": "open", "body": "This replaces #980."}
    hook = RecoverHook()

    assert feeder.review_base_unless_stacked(ticket, C, recover=hook) is None

    assert hook.calls == [[939, 982]]


@pytest.mark.parametrize("lineage", ["text", "recorded"])
def test_chain_predecessors_are_recoverable_and_hook_called_once(tmp_path: Path, lineage: str) -> None:
    feeder, queue, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    if lineage == "recorded":
        github.filed[HOME, 980].update(author="someone-else", body="")
        with queue.connect() as connection:
            connection.execute(
                "CREATE TABLE split_lineage (repo TEXT NOT NULL, child_issue INTEGER NOT NULL, "
                "parent_issue INTEGER NOT NULL, parent_pr INTEGER NOT NULL)"
            )
            connection.execute("INSERT INTO split_lineage VALUES (?, 980, 977, 978)", (HOME,))
    hook = RecoverHook()

    for poller in (feeder, feeder, make_feeder(tmp_path, github=github)[0]):
        assert poller.review_base_unless_stacked(ticket, C, recover=hook) is None

    assert hook.calls == [[939, 982]]
    [wake] = grok_wakes(tmp_path)
    assert wake["source_comment_id"] == "feeder-stack-abandoned:1008:939,982:queued"
    detail = json.loads(wake["detail"])
    assert detail["outcome"] == "queued" and detail["active"] == []
    assert detail["detail"].endswith(" Recovery was queued.")

    github.branch_commits[HOME, "factory/issue-1007"] = (A, B, C, OWN)
    github.branches[HOME, "factory/issue-1007"] = OWN
    for _ in range(2):
        assert feeder.review_base_unless_stacked(ticket, OWN, recover=hook) is None
    assert hook.calls == [[939, 982]], "a later head that still carries the set is not recovered again"
    assert [wake["source_comment_id"] for wake in grok_wakes(tmp_path)][1:] == [
        "feeder-stack-abandoned:1008:939,982:decision"
    ]


def test_a_failed_wake_write_does_not_repeat_the_recovery(tmp_path: Path) -> None:
    feeder, queue, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    hook = RecoverHook()
    with queue.connect() as connection:
        connection.execute(
            "CREATE TRIGGER no_wake BEFORE INSERT ON jobs WHEN NEW.action = 'blocked' "
            "BEGIN SELECT RAISE(ABORT, 'no wake'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="no wake"):
        feeder.review_base_unless_stacked(ticket, C, recover=hook)
    with queue.connect() as connection:
        connection.execute("DROP TRIGGER no_wake")

    restarted = make_feeder(tmp_path, github=github)[0]
    assert restarted.review_base_unless_stacked(ticket, C, recover=hook) is None

    assert hook.calls == [[939, 982]]
    [wake] = grok_wakes(tmp_path)
    assert wake["source_comment_id"] == "feeder-stack-abandoned:1008:939,982:queued"


def test_a_raising_hook_is_not_called_again_and_leaves_a_decision(tmp_path: Path) -> None:
    feeder, queue, _, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    calls = []

    def failing(blockers) -> bool:
        calls.append([blocker.pr for blocker in blockers])
        raise RuntimeError("recovery broke")

    with pytest.raises(RuntimeError, match="recovery broke"):
        feeder.review_base_unless_stacked(ticket, C, recover=failing)
    hook = RecoverHook()

    assert_held_for_a_decision(tmp_path, feeder, queue, ticket, hook, "939,982")

    assert calls == [[939, 982]] and hook.calls == []


def test_a_changed_blocker_set_gets_its_own_recovery(tmp_path: Path) -> None:
    feeder, _, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    hook = RecoverHook(queued=False)
    assert feeder.review_base_unless_stacked(ticket, C, recover=hook) is None
    github.pulls[HOME, 939]["state"] = "closed"

    for _ in range(2):
        assert feeder.review_base_unless_stacked(ticket, C, recover=hook) is None

    assert hook.calls == [[939, 982], [982]]


def test_an_unmapped_pr_is_recovered_through_its_named_source_issue(tmp_path: Path) -> None:
    feeder, queue, _, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    with queue.connect() as connection:
        connection.execute("DELETE FROM feeder_items WHERE pr_number = '1008'")
    hook = RecoverHook()

    assert feeder.review_base_unless_stacked(replace(ticket, source_issue="#1007"), C, recover=hook) is None

    assert hook.calls == [[939, 982]]


def test_1008_case_with_939_982_and_1014_is_a_decision(tmp_path: Path) -> None:
    feeder, queue, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    github.branches[HOME, "manual"] = C
    github.branch_commits[HOME, "manual"] = (A, B, C)
    github.pulls[HOME, 1014] = {"head": "manual", "base": "main"}
    hook = RecoverHook()

    detail = assert_held_for_a_decision(tmp_path, feeder, queue, ticket, hook, "939,982")

    assert hook.calls == []
    assert detail["active"] == [1014] and "Still blocked by #1014." in detail["detail"]
    assert "#939 (issue #925), #982 (issue #980)" in detail["detail"]


def test_abandoned_plus_active_blocker_is_a_decision(tmp_path: Path) -> None:
    feeder, queue, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    github.filed[HOME, 980].update(state="open", reason=None)
    hook = RecoverHook()

    detail = assert_held_for_a_decision(tmp_path, feeder, queue, ticket, hook, "939")

    assert hook.calls == [] and detail["active"] == [982]


@pytest.mark.parametrize("ticket_text", [
    {"body": "Fix the assistant form. See #980."},
    {"body": "> This replaces #980."},
    {"body": "This replaces #925."},
    {"author": "someone-else"},
    {"body": "PR [#1234](https://github.com/owner/app/pull/1234) replaces #980."},
    {"body": "This replaces #925, and #980 is unrelated."},
    {"body": "This replaces #1234, and #980 — an unrelated issue — was abandoned separately."},
    {"body": "This replaces #1234, and #980, an unrelated issue, now needs review."},
    {"body": "Fix form spacing.\n\n<!-- Historical example:\nSplit from #1009 (plan x).\n-->"},
    {"body": "Fix form <!--\nSplit from #1009 (plan x).\n--> spacing."},
    {"body": "This form was\nSplit from #1009 by hand."},
], ids=[
    "none", "quoted", "one-of-two", "untrusted", "linked-subject", "other-clause", "other-clause-aside",
    "other-clause-now", "hidden-split", "inline-hidden-split", "mid-sentence-split",
])
def test_unrelated_branch_sharing_abandoned_commit_keeps_hold(tmp_path: Path, ticket_text: dict) -> None:
    feeder, queue, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path, **ticket_text)
    github.filed[HOME, 1009] = {"state": "open", "body": "This replaces #980."}
    github.filed[HOME, 1234] = {"state": "closed", "reason": "not_planned", "body": ""}
    hook = RecoverHook()

    assert_held_for_a_decision(tmp_path, feeder, queue, ticket, hook, "939,982")

    assert hook.calls == []


def test_hook_refusal_keeps_hold(tmp_path: Path) -> None:
    feeder, queue, _, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    hook = RecoverHook(queued=False)

    assert_held_for_a_decision(tmp_path, feeder, queue, ticket, hook, "939,982")

    assert hook.calls == [[939, 982]]


def recovery_jobs(queue) -> list[Job]:
    with queue.connect() as connection:
        rows = connection.execute("SELECT * FROM jobs WHERE dedupe_key LIKE 't-port:%' ORDER BY rowid").fetchall()
        return [_job(row, connection) for row in rows]


def set_ticket_state(queue, state: str, review_round: int = 0) -> None:
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, generation, workflow_state, review_round)"
            " VALUES (?, '1008', 0, 0, 1, ?, ?) ON CONFLICT DO UPDATE SET"
            " workflow_state = excluded.workflow_state, review_round = excluded.review_round",
            (HOME, state, review_round),
        )


def workflow_state(queue) -> tuple[str, int]:
    with queue.connect() as connection:
        return tuple(connection.execute(
            "SELECT workflow_state, review_round FROM ticket_state WHERE ticket_id = '1008'"
        ).fetchone())


def ready_outcomes(dispatcher, *tickets) -> list[tuple[bool, str]]:
    on_ready, outcomes = dispatcher._t2, []
    dispatcher._t2 = lambda *args: outcomes.append(on_ready(*args)) or outcomes[-1]
    for ticket in tickets:
        dispatcher.process(ticket)
    dispatcher._t2 = on_ready
    return outcomes


def wake_outcomes(tmp_path: Path) -> list[str]:
    return [wake["source_comment_id"].rsplit(":", 1)[1] for wake in grok_wakes(tmp_path)]


def finish_recovery(queue, comment_id: str) -> None:
    job = queue.claim("claude")
    assert job is not None and job.id == recovery_jobs(queue)[-1].id
    queue.finish(job.id, owner="claude", handoff_comment_id=comment_id)


def rebuilt(github: FakeGitHub, ticket: TrackedTicket, *, carried=(), ci: str = "success") -> TrackedTicket:
    github.branch_commits[HOME, "factory/issue-1007"] = (*carried, OWN)
    github.branches[HOME, "factory/issue-1007"] = OWN
    ready = replace(ready_for(OWN), id="10002", created_at=10002.0)
    return replace(
        ticket, comments=(*ticket.comments, ready), current_head=OWN, ci={OWN: CIResult(ci)},
    )


@pytest.mark.parametrize("state", ["building", "fixing"])
def test_replacement_of_abandoned_chain_gets_one_recovery_across_polls_and_restarts(
    tmp_path: Path, state: str
) -> None:
    feeder, queue, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    ticket = replace(ticket, git_branch_name="factory/issue-1007")
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, state)
    old_prs = {pr: dict(github.pulls[HOME, pr]) for pr in (939, 982)}

    outcomes = ready_outcomes(dispatcher, ticket, ticket)
    restarted = dispatcher_for(tmp_path, queue, feeder=make_feeder(tmp_path, github=github)[0])
    outcomes += ready_outcomes(restarted, ticket)
    with queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = 'done' WHERE dedupe_key LIKE 't-port:%'")
        connection.execute("DELETE FROM feeder_stack_recovery")
    outcomes += ready_outcomes(restarted, ticket)

    assert outcomes == [(False, "stacked-held")] * 4
    [job] = recovery_jobs(queue)
    assert (job.request.action, job.request.recipient, job.request.head) == ("fix", "claude", C)
    step = detail_of(job)["rebase"]
    assert step == {"from_state": state, "from_head": C, "round": 0, "port": True}
    assert workflow_state(queue) == ("fixing", 0)
    assert dispatcher.review_actions.states == ["fixing"]
    assert reviews(queue) == []
    assert wake_outcomes(tmp_path) == ["queued", "decision"], "a lost claim row never repeats the recovery"

    method = render_brief(job, bot="claude-bot", context=None).split("## Method\n", 1)[1]
    for command in (
        "git checkout -B factory/issue-1007 origin/main",
        f"origin/main {C}",
        f"git push --force-with-lease=factory/issue-1007:{C} origin HEAD:factory/issue-1007",
    ):
        assert command in method

    assert {pr: github.pulls[HOME, pr] for pr in old_prs} == old_prs
    assert {call.split(":", 1)[0] for call in github.calls} <= {"ahead", "issue-record"}, "reads only"
    assert github.posted == {} and github.labels == {}


@pytest.mark.parametrize("completed, state", [(0, "building"), (1, "fixing"), (1, "handed-off"), (1, "merge-queue")])
def test_rebuilt_head_green_gets_full_review(tmp_path: Path, completed: int, state: str) -> None:
    feeder, queue, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    ticket = replace(ticket, risk="high", factory=replace(factory(), block_on="user-impact"))
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    dispatcher.rebase_classifier = lambda *args: RebaseScope(C, A, B)
    dispatcher._reviewed_head = lambda *args: C
    set_ticket_state(queue, state, completed)
    if state in ("handed-off", "merge-queue"):
        with queue.connect() as connection:
            connection.execute("UPDATE ticket_state SET approved_head = ?", (A,))
        completed += 1
    dispatcher.process(ticket)
    assert workflow_state(queue) == ("fixing", completed)
    finish_recovery(queue, "10002")

    assert ready_outcomes(dispatcher, rebuilt(github, ticket, ci="pending"))[-1] == (False, "ci-pending")
    assert reviews(queue) == []
    green = rebuilt(github, ticket)
    assert ready_outcomes(dispatcher, green)[-1] == (True, "queued-review")
    dispatcher.process(green)

    [review] = reviews(queue)
    detail = detail_of(review)
    assert review.request.head == OWN
    assert detail["round"] == f"{completed + 1}/3"
    assert "rebase" not in detail and "source" not in detail
    assert review_mode(facts_of(review, detail, None))[0] == "full"
    with queue.connect() as connection:
        assert connection.execute("SELECT approved_head FROM ticket_state").fetchone()[0] is None


DELTA_ONLY = (
    "review the delta", "code the delta did not change", "A variant of a rule an earlier round",
    "sits in code this PR did not change in the last round", "Compact follow-up verdict", "On follow-up rounds",
)


@pytest.mark.parametrize("policy", [
    {"block_on": "any-failure"},
    {"block_on": "user-impact"},
    {"block_on": "user-impact", "followup_from_round": 2},
    {"block_on": "any-failure", "followup_from_round": 2},
], ids=["any-failure", "user-impact", "user-impact-followups", "any-failure-followups"])
def test_rebuilt_head_brief_has_no_delta_scope_on_a_later_round(tmp_path: Path, policy: dict) -> None:
    feeder, queue, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    config = replace(factory(), **policy)
    ticket = replace(ticket, risk="high", factory=config)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "fixing", 1)
    dispatcher.process(ticket)
    finish_recovery(queue, "10002")
    dispatcher.process(rebuilt(github, ticket))
    [review] = reviews(queue)
    detail = detail_of(review)
    detail["evidence"]["findings"] = {"reviewed_head": C, "findings": [
        {"id": "f-1", "rule": "ac-1", "round": 1, "text": "f-1. Rule: ac-1. It fails.", "url": None}
    ]}

    def brief(**changes) -> str:
        request = replace(review.request, detail=json.dumps({**detail, **changes}))
        context = FactoryContext(config=config, body="", truncated=False)
        return render_brief(
            replace(review, request=request), bot="codex-bot", context=context, factory_root=str(Path(__file__).resolve().parents[1])
        )

    full, ordinary = brief(), brief(ported=False)

    assert "Mode: `full`" in full and "Read the whole diff" in full
    assert [text for text in DELTA_ONLY if text in full] == []
    assert "Account for each earlier open `f-<n>`" in full and "f-1. Rule: ac-1. It fails." in full
    assert "review the delta" in ordinary and "code the delta did not change" in ordinary
    repeat = "breaks the same rule as an earlier round's blocker"
    assert (repeat in full) is (repeat in ordinary) is ("followup_from_round" not in policy)


def test_the_round_after_the_rebuilt_heads_review_is_an_ordinary_round(tmp_path: Path) -> None:
    feeder, queue, _, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "building")
    dispatcher.process(ticket)

    def ported(round_number: int, **kwargs) -> bool:
        detail = json.loads(dispatcher._job_detail(
            ticket, action="review", head=OWN, round_number=round_number, **kwargs
        ))
        return detail.get("ported") is True

    assert ported(1) and not ported(2) and not ported(1, source="qa-evidence")


def test_recovery_waits_for_an_active_job_without_spending_it(tmp_path: Path) -> None:
    feeder, queue, _, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "building")
    queue.enqueue(
        JobRequest(repo=HOME, ticket_id="1008", action="build", recipient="claude",
                   source_comment_id="go-1", timeout_seconds=60),
        dedupe_key="build-1008",
    )
    build = queue.claim("claude")

    assert ready_outcomes(dispatcher, ticket, ticket) == [(False, "stacked-held")] * 2
    assert recovery_jobs(queue) == [] and grok_wakes(tmp_path) == []
    with queue.connect() as connection:
        assert connection.execute("SELECT count(*) FROM feeder_stack_recovery").fetchone()[0] == 0

    queue.finish(build.id, owner="claude", handoff_comment_id="10001")
    dispatcher.process(ticket)
    dispatcher.process(ticket)

    assert len(recovery_jobs(queue)) == 1 and wake_outcomes(tmp_path) == ["queued"]


def test_a_failed_state_label_write_still_counts_the_queued_recovery(tmp_path: Path) -> None:
    feeder, queue, _, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    dispatcher.review_actions.state_failures.add((HOME, "fixing"))
    set_ticket_state(queue, "building")

    assert ready_outcomes(dispatcher, ticket) == [(False, "stacked-held")]

    assert len(recovery_jobs(queue)) == 1 and wake_outcomes(tmp_path) == ["queued"]


def test_closing_the_old_prs_does_not_review_the_old_head_mid_recovery(tmp_path: Path) -> None:
    feeder, queue, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "building")
    dispatcher.process(ticket)
    for pr in (939, 982):
        github.pulls[HOME, pr]["state"] = "closed"

    assert ready_outcomes(dispatcher, ticket) == [(False, "stacked-held")]
    assert reviews(queue) == []


def test_a_green_head_pushed_without_a_ready_queues_the_same_recovery(tmp_path: Path) -> None:
    feeder, queue, _, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    ticket = replace(ticket, comments=(ready_for(A),))
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "fixing")

    for _ in range(2):
        dispatcher._review_unannounced_green(ticket)

    [job] = recovery_jobs(queue)
    assert job.request.head == C
    assert reviews(queue) == [] and wake_outcomes(tmp_path) == ["queued"]


@pytest.mark.parametrize("ci", ["success", "pending"])
@pytest.mark.parametrize("blocker", ["later-duplicate-1014", "active-982"])
def test_1008_case_with_939_982_and_1014_holds_without_rewrite_or_review(
    tmp_path: Path, blocker: str, ci: str
) -> None:
    feeder, queue, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    if blocker == "active-982":
        github.filed[HOME, 980].update(state="open", reason=None)
    else:
        github.branches[HOME, "manual"] = C
        github.branch_commits[HOME, "manual"] = (A, B, C)
        github.pulls[HOME, 1014] = {"head": "manual", "base": "main"}
    if ci == "pending":
        ticket = replace(
            ticket, ci={C: CIResult("pending")}, factory=replace(factory(), start_before_ci=True)
        )
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "building")

    assert ready_outcomes(dispatcher, ticket, ticket) == [(False, "stacked-held")] * 2

    assert recovery_jobs(queue) == [] and reviews(queue) == []
    assert workflow_state(queue) == ("building", 0)
    assert wake_outcomes(tmp_path) == ["decision"]


def recovery_questions(comment_id: str = "10002") -> Comment:
    return Comment(
        id=comment_id, author="maxharris1", created_at=float(comment_id),
        body=format_comment(Handoff(
            fields=(("kind", "questions"), ("from", "claude-bot"), ("role", "builder")),
            body="The lease push was rejected as stale info. Nothing was pushed. Who owns the branch?",
        )),
    )


def answers(comment_id: str) -> Comment:
    return Comment(
        id=comment_id, author="maxharris1", created_at=float(comment_id),
        body=format_comment(Handoff(
            fields=(("kind", "answers"), ("from", "grok-bot"), ("role", "orchestrator")),
            body="1. The builder owns it.",
        )),
    )


def pause(queue) -> tuple[str, str | None, str | None]:
    with queue.connect() as connection:
        return tuple(connection.execute(
            "SELECT workflow_state, paused_action, paused_question_id FROM ticket_state WHERE ticket_id = '1008'"
        ).fetchone())


def handled(queue, comment_id: str) -> str:
    with queue.connect() as connection:
        return connection.execute(
            "SELECT outcome FROM handled_comments WHERE comment_id = ?", (comment_id,)
        ).fetchone()[0]


def test_a_changed_blocker_set_does_not_break_the_recovery_questions(tmp_path: Path) -> None:
    feeder, queue, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "building")
    dispatcher.process(ticket)
    finish_recovery(queue, "10002")
    asked = replace(ticket, comments=(*ticket.comments, recovery_questions()))
    dispatcher.process(asked)
    github.pulls[HOME, 939]["state"] = "closed"

    dispatcher.process(asked)

    assert pause(queue) == ("waiting-max", "fix", "10002")
    assert len(recovery_jobs(queue)) == 1 and reviews(queue) == []
    dispatcher.process(replace(asked, comments=(*asked.comments, answers("10003"))))
    assert handled(queue, "10003") == "resumed-fix"
    assert pause(queue)[0] == "fixing" and len(recovery_jobs(queue)) == 1


def test_a_first_recovery_waits_for_the_answer_to_an_open_question(tmp_path: Path) -> None:
    feeder, queue, _, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "waiting-max")
    with queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET paused_action = 'fix', paused_question_id = '9999'")

    assert ready_outcomes(dispatcher, ticket, ticket) == [(False, "stacked-held")] * 2
    assert pause(queue) == ("waiting-max", "fix", "9999")
    assert recovery_jobs(queue) == [] and grok_wakes(tmp_path) == []

    with queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET paused_action = NULL, paused_question_id = NULL")
    set_ticket_state(queue, "fixing")
    dispatcher.process(ticket)

    assert len(recovery_jobs(queue)) == 1 and wake_outcomes(tmp_path) == ["queued"]


def test_recovery_questions_keep_hold(tmp_path: Path) -> None:
    feeder, queue, _, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "building")
    dispatcher.process(ticket)
    finish_recovery(queue, "10002")
    asked = replace(ticket, comments=(*ticket.comments, recovery_questions()))

    outcomes = ready_outcomes(dispatcher, asked, asked)

    assert set(outcomes) == {(False, "stacked-held")}
    assert workflow_state(queue)[0] == "waiting-max"
    assert len(recovery_jobs(queue)) == 1 and reviews(queue) == []


@pytest.mark.parametrize("carried", [(A, B), (B,)], ids=["same-set", "smaller-set"])
def test_second_carry_after_recovery_keeps_hold(tmp_path: Path, carried: tuple[str, ...]) -> None:
    feeder, queue, github, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "building")
    dispatcher.process(ticket)
    finish_recovery(queue, "10002")
    github.branch_commits[HOME, "factory/issue-980"] = carried
    still_carrying = rebuilt(github, ticket, carried=carried)

    outcomes = ready_outcomes(dispatcher, still_carrying, still_carrying)

    assert outcomes[-1] == (False, "stacked-held")
    assert len(recovery_jobs(queue)) == 1 and reviews(queue) == []
    assert wake_outcomes(tmp_path) == ["queued", "decision"]


def test_unrelated_branch_sharing_abandoned_commit_keeps_hold_at_the_dispatcher(tmp_path: Path) -> None:
    feeder, queue, _, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path, body="Fix it. See #980.")
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "building")

    assert ready_outcomes(dispatcher, ticket, ticket) == [(False, "stacked-held")] * 2

    assert recovery_jobs(queue) == [] and reviews(queue) == []
    assert wake_outcomes(tmp_path) == ["decision"]


@pytest.mark.parametrize("hold, labels, wakes", [
    (None, ("factory:hold",), ["decision"]),
    (HoldConfig(label="Do-Not-Touch"), ("do-not-touch",), ["decision"]),
    (HoldConfig(), None, []),
    ("gate-fault", (), []),
], ids=["default-label", "configured-label", "labels-unread", "hold-config-unread"])
def test_explicit_hold_blocks_review_and_recovery(tmp_path: Path, hold, labels, wakes: list[str]) -> None:
    feeder, queue, _, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    config = {"gate_faults": ("hold is not a mapping",)} if hold == "gate-fault" else {"hold": hold}
    ticket = replace(ticket, labels=labels, factory=replace(factory(), **config))
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "building")

    assert ready_outcomes(dispatcher, ticket, ticket) == [(False, "stacked-held")] * 2

    assert recovery_jobs(queue) == [] and reviews(queue) == []
    assert wake_outcomes(tmp_path) == wakes


def label_event(action: str, actor: str) -> LabelEvent:
    return LabelEvent(id="1", action=action, label="factory:hold", actor=actor, created_at=10.0)


@pytest.mark.parametrize("events, jobs, wakes", [
    ((label_event("unlabeled", "random-user"),), 0, ["decision"]),
    ((label_event("labeled", "maxharris1"),), 0, ["decision"]),
    (None, 0, []),
    ((label_event("unlabeled", "maxharris1"),), 1, ["queued"]),
    ((), 1, ["queued"]),
], ids=["removed-by-other", "list-lacks-label", "events-unread", "removed-by-approver", "never-labeled"])
def test_recovery_reads_the_hold_label_by_its_events(tmp_path: Path, events, jobs: int, wakes: list[str]) -> None:
    feeder, queue, _, ticket = pr_1008_carrying_abandoned_982_and_939(tmp_path)
    ticket = replace(
        ticket, labels=(), label_events=events, changed_files=("lib/foo.py",),
        factory=replace(factory(), hold=HoldConfig(approver="maxharris1")),
    )
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    set_ticket_state(queue, "building")
    assert dispatcher.holds.decision(ticket, C).blocks is (jobs == 0)

    assert ready_outcomes(dispatcher, ticket, ticket) == [(False, "stacked-held")] * 2

    assert len(recovery_jobs(queue)) == jobs and reviews(queue) == []
    assert wake_outcomes(tmp_path) == wakes


@pytest.mark.parametrize("merged", [True, False])
def test_blocker_merged_or_closed_releases_the_hold_before_review(tmp_path: Path, merged: bool) -> None:
    dispatcher, queue, github, source = build_ready(tmp_path)
    map_blocker(queue, 113, "108", state="fed")
    github.filed[HOME, 108] = {"state": "open", "body": "", "labels": ()}

    dispatcher.poll_once(source)
    dispatcher.poll_once(source)

    assert reviews(queue) == []
    wakes = grok_wakes(tmp_path)
    assert len(wakes) == 1, "one wake however many polls hold it"
    assert json.loads(wakes[0]["detail"])["pulls"] == [113]
    assert wakes[0]["source_comment_id"] == "feeder-stack:501:113"

    github.pulls[HOME, 113].update(merged=merged, state="closed")
    dispatcher.poll_once(source)

    assert [job.request.head for job in reviews(queue)] == [C]


def test_a_failed_stack_read_leaves_the_ready_for_the_next_poll(tmp_path: Path) -> None:
    dispatcher, queue, github, source = build_ready(tmp_path)
    snapshot = github.open_pull_commits
    failures = [GitHubAdapterError("gh api graphql exited 1")]

    def flaky(repo: str):
        if failures:
            raise failures.pop()
        return snapshot(repo)

    github.open_pull_commits = flaky
    dispatcher.poll_once(source)

    assert reviews(queue) == []
    assert grok_wakes(tmp_path) == []

    dispatcher.poll_once(source)

    assert reviews(queue) == []
    assert [json.loads(wake["detail"])["pulls"] for wake in grok_wakes(tmp_path)] == [[113]]

    github.pulls[(HOME, 113)].update(merged=True, state="closed")
    dispatcher.poll_once(source)

    assert [job.request.head for job in reviews(queue)] == [C]


def test_each_stacked_set_reaches_grok_under_its_own_identity(tmp_path: Path) -> None:
    github = stacked_github()
    feeder, queue, _, _ = make_feeder(tmp_path, github=github)
    delivery = FakeGrokDelivery()
    dispatcher = Dispatcher(
        tmp_path / "orch.db", queue, trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(), grok_delivery=delivery,
    )
    feeder.feed_once()
    dispatcher._deliver_grok_jobs(set())
    github.branches[(HOME, "factory/issue-109")] = A
    github.branch_commits[(HOME, "factory/issue-109")] = (A,)
    github.pulls[(HOME, 114)] = {"head": "factory/issue-109", "base": "main", "title": "t",
                                 "body": "", "draft": True}
    feeder.feed_once()
    feeder.feed_once()
    dispatcher._deliver_grok_jobs(set())

    assert [json.loads(job.request.detail)["pulls"] for job in delivery.jobs] == [[113], [113, 114]]
    assert len(set(delivery.logical_keys)) == 2


def ready_for(head: str) -> Comment:
    return Comment(
        id="10001", author="maxharris1", created_at=10001.0,
        body=format_comment(Handoff(
            fields=(("kind", "ready"), ("from", "claude-bot"), ("role", "builder"), ("head", head)),
            body="Ready.",
        )),
    )


@pytest.mark.parametrize("pull_ref", ["actual/pr-branch", "actual/pr+branch", None])
def test_a_linked_linear_pr_is_held_on_its_reviewed_head(tmp_path: Path, pull_ref: str | None) -> None:
    repo, suggested = "acme/widgets", "suggested/aut-42"
    gh = FakeGh(FACTORY.format(tickets="linear", ship="handoff"))
    gh.head = C
    gh.pull = {"state": "open", "title": "Fix login",
               "head": {"ref": pull_ref} if pull_ref else {}}
    item = live_linear_issue()
    item["gitBranchName"] = suggested
    source = LivePollSource(
        config(linear=True), environ={"LINEAR_KEY": "test-value"},
        gh_runner=gh, linear_transport=linear_transport_for(item),
    )
    source.begin_cycle()
    ticket = source._linear_ticket(source.config.projects[0], item)
    assert ticket.current_head == C

    pr_branch = pull_ref or "linked/pr"
    github = FakeGitHub()
    github.branches[(repo, suggested)] = A
    github.branches[(repo, pr_branch)] = C
    github.branch_commits[(repo, pr_branch)] = (B, C)
    github.branches[(repo, "upstream/pr-113")] = B
    github.pulls[(repo, 12)] = {"head": pr_branch, "base": "main"}
    github.pulls[(repo, 113)] = {"head": "upstream/pr-113", "base": "main"}
    feeder, queue, _, _ = make_feeder(
        tmp_path, github=github, orch=GITHUB_ORCH.replace("owner/app", repo)
    )
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    dispatcher.process(replace(ticket, comments=(ready_for(C),), factory_md=ticket.factory))

    assert reviews(queue) == []
    assert [json.loads(wake["detail"])["pulls"] for wake in grok_wakes(tmp_path)] == [[113]]


def test_a_pr_from_another_repo_never_holds_a_review(tmp_path: Path) -> None:
    repo = "acme/widgets"
    reads = RecordedGh()
    reads.route((f"repos/{repo}/compare/main...{C}",),
                ok({"total_commits": 1, "commits": [{"sha": C}]}))
    reads.route((f"repos/{repo}/pulls/12",), ok({"base": {"ref": "main"}}))
    reads.route(
        ("graphql", "-f", f"query={OPEN_PULL_COMMITS_QUERY}", "-f", "owner=acme", "-f", "name=widgets"),
        open_pulls_page({**open_pull(113, [C], head=C), "isCrossRepository": True}, open_pull(12, [C], head=C)),
    )
    feeder, queue, _, _ = make_feeder(tmp_path, orch=GITHUB_ORCH.replace("owner/app", repo))
    feeder.github = GitHubIntakeClient(reads)
    cfg = config()
    project = replace(cfg.projects[0], ready_starts_review=True)
    gh = FakeGh(FACTORY.format(tickets="github", ship="handoff"))
    gh.head = C
    source = LivePollSource(replace(cfg, projects=(project,)), gh_runner=gh)
    source.begin_cycle()
    ticket = source._github_ticket(project, source._factory(project), "12")
    dispatcher_for(tmp_path, queue, feeder=feeder).process(replace(ticket, comments=(ready_for(C),)))

    assert [job.request.head for job in reviews(queue)] == [C]
    assert grok_wakes(tmp_path) == []


def test_a_fork_pr_is_held_on_its_pinned_head_not_a_same_named_base_branch(tmp_path: Path) -> None:
    repo = "acme/widgets"
    cfg = config()
    project = replace(cfg.projects[0], ready_starts_review=True)
    cfg = replace(cfg, projects=(project,))
    gh = FakeGh(FACTORY.format(tickets="github", ship="handoff"))
    gh.head = C
    gh.pull = {"state": "open", "title": "Fix login",
               "head": {"ref": "feature", "label": "contributor:feature",
                        "repo": {"full_name": "contributor/widgets"}}}
    source = LivePollSource(cfg, gh_runner=gh)
    source.begin_cycle()
    ticket = source._github_ticket(project, source._factory(project), "12")

    reads = RecordedGh()
    prefix = f"repos/{repo}"
    reads.route((f"{prefix}/compare/main...feature",),
                ok({"total_commits": 1, "commits": [{"sha": A}]}))
    reads.route((f"{prefix}/compare/main...{C}",),
                ok({"total_commits": 2, "commits": [{"sha": B}, {"sha": C}]}))
    reads.route((f"{prefix}/pulls/12",), ok({"base": {"ref": "main"}}))
    reads.route(
        ("graphql", "-f", f"query={OPEN_PULL_COMMITS_QUERY}", "-f", "owner=acme", "-f", "name=widgets"),
        open_pulls_page(open_pull(113, [B], head=B), open_pull(12, [C], head=C)),
    )
    feeder, queue, _, _ = make_feeder(tmp_path, orch=GITHUB_ORCH.replace("owner/app", repo))
    feeder.github = GitHubIntakeClient(reads)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    dispatcher.process(replace(ticket, comments=(ready_for(C),)))

    assert reviews(queue) == []
    assert [json.loads(wake["detail"])["pulls"] for wake in grok_wakes(tmp_path)] == [[113]]
    assert not [call for call in reads.calls if "compare/main...feature" in str(call)]


LINEAR_REPO = "acme/linear-app"
FEATURE = "feature/upload-only-intake"
AUT = linear_issue("AUT-2231")
F1, F2, OTHER, OWN = "1" * 40, "2" * 40, "3" * 40, "4" * 40
DEV = "7" * 40
BASE_NOTE = (
    f"feeder: {LINEAR_REPO}#AUT-2231 recorded base dev differs from PR base {FEATURE}; "
    "using the PR base"
)


def upload_only_intake(
    github: FakeGitHub, *, beyond_base: tuple[str, ...] = (), dev_merge: bool = False
) -> None:
    on_dev = (DEV,) if dev_merge else ()
    pulls = [(1400, FEATURE, (F1, F2)), (1452, "max/aut-2200", (F1,)),
             (1470, "max/aut-2240", (F1, F2, OTHER, *on_dev))]
    if dev_merge:
        pulls.append((1475, "max/aut-2250", (DEV, "8" * 40)))
    for number, head, commits in pulls:
        github.branches[(LINEAR_REPO, head)] = commits[-1]
        github.branch_commits[(LINEAR_REPO, head)] = commits
        github.pulls[(LINEAR_REPO, number)] = {"head": head, "base": "dev"}
    github.branch_commits[(LINEAR_REPO, "dev")] = on_dev
    github.branches[(LINEAR_REPO, AUT.branch)] = OWN
    github.branch_commits[(LINEAR_REPO, AUT.branch)] = (F1, F2, *beyond_base, OWN)


def linear_feeder(tmp_path: Path, github: FakeGitHub):
    linear = FakeLinear()
    linear.issues = [AUT]
    feeder, queue, _, _ = make_feeder(tmp_path, orch=LINEAR_ORCH, github=github, linear=linear,
                                      factory_text=LINEAR_FACTORY_MD)
    logs: list[str] = []
    feeder.log = logs.append
    return feeder, queue, linear, logs


def review_after_retarget(
    tmp_path: Path, *, beyond_base: tuple[str, ...] = (), dev_merge: bool = False
):
    github = FakeGitHub()
    github._next_pr = 1460
    feeder, queue, _, logs = linear_feeder(tmp_path, github)
    assert [ref.ticket_id for ref in feeder.feed_once().fed] == ["AUT-2231"]
    assert rows(tmp_path / "orch.db")["AUT-2231"]["base_branch"] == "dev"
    upload_only_intake(github, beyond_base=beyond_base, dev_merge=dev_merge)
    github.pulls[(LINEAR_REPO, 1461)]["base"] = FEATURE
    ticket = TrackedTicket(
        repo=LINEAR_REPO, ticket_id="AUT-2231",
        factory=replace(factory(tickets="linear", ship="handoff"), base_branch="dev"),
        comments=(ready_for(OWN),), current_head=OWN, ci={OWN: CIResult("success")},
        risk="low", pr_number="1461", ready_starts_review=True,
    )
    return dispatcher_for(tmp_path, queue, feeder=feeder), queue, ticket, logs


def test_a_pr_on_a_feature_base_is_reviewed_against_that_base(tmp_path: Path) -> None:
    dispatcher, queue, ticket, logs = review_after_retarget(tmp_path)

    dispatcher.process(ticket)

    queued = reviews(queue)
    assert [job.request.head for job in queued] == [OWN]
    assert grok_wakes(tmp_path) == []
    assert logs.count(BASE_NOTE) == 1
    assert rows(tmp_path / "orch.db")["AUT-2231"]["base_branch"] == FEATURE
    assert json.loads(queued[0].request.detail)["base_branch"] == FEATURE
    brief = job_section(queued[0], "codex-bot", "review", facts_of(queued[0], detail_of(queued[0]), None), None)
    assert f"- base branch: {FEATURE}" in brief.splitlines()


def test_a_head_carrying_another_pr_beyond_its_pr_base_is_still_held(tmp_path: Path) -> None:
    dispatcher, queue, ticket, logs = review_after_retarget(tmp_path, beyond_base=(OTHER,))

    dispatcher.process(ticket)
    dispatcher.process(ticket)

    assert reviews(queue) == []
    assert [json.loads(wake["detail"])["pulls"] for wake in grok_wakes(tmp_path)] == [[1470]]
    assert logs.count(BASE_NOTE) == 1, "noted once per head however many polls hold it"
    assert rows(tmp_path / "orch.db")["AUT-2231"]["base_branch"] == FEATURE


def test_a_merge_of_dev_that_open_dev_prs_carry_does_not_hold_review(tmp_path: Path) -> None:
    dispatcher, queue, ticket, _ = review_after_retarget(tmp_path, beyond_base=(DEV,), dev_merge=True)

    dispatcher.process(ticket)

    queued = reviews(queue)
    assert [job.request.head for job in queued] == [OWN]
    assert json.loads(queued[0].request.detail)["base_branch"] == FEATURE
    assert grok_wakes(tmp_path) == []


def test_intake_feeds_a_branch_carrying_a_merge_of_dev(tmp_path: Path) -> None:
    github = FakeGitHub()
    upload_only_intake(github, beyond_base=(DEV,), dev_merge=True)
    github.pulls[(LINEAR_REPO, 1461)] = {"head": AUT.branch, "base": FEATURE}
    feeder, _, _, _ = linear_feeder(tmp_path, github)

    report = feeder.feed_once()

    assert [ref.ticket_id for ref in report.fed] == ["AUT-2231"] and report.blocked == 0
    assert grok_wakes(tmp_path) == []


def test_intake_holds_on_a_feature_pr_carrying_a_commit_dev_already_has(tmp_path: Path) -> None:
    github = FakeGitHub()
    upload_only_intake(github, beyond_base=(DEV,), dev_merge=True)
    github.branches[(LINEAR_REPO, "max/aut-2260")] = "9" * 40
    github.branch_commits[(LINEAR_REPO, "max/aut-2260")] = (F1, F2, DEV, "9" * 40)
    github.pulls[(LINEAR_REPO, 1480)] = {"head": "max/aut-2260", "base": FEATURE}
    github.pulls[(LINEAR_REPO, 1461)] = {"head": AUT.branch, "base": FEATURE}
    feeder, _, _, _ = linear_feeder(tmp_path, github)

    report = feeder.feed_once()

    assert report.fed == () and report.blocked == 1
    assert rows(tmp_path / "orch.db")["AUT-2231"]["waiting_reason"] == (
        f"waiting on #1480 (branch {AUT.branch} carries its commits)"
    )


def test_intake_reuses_an_open_pr_against_its_own_base(tmp_path: Path) -> None:
    github = FakeGitHub()
    upload_only_intake(github)
    github.pulls[(LINEAR_REPO, 1461)] = {"head": AUT.branch, "base": FEATURE}
    feeder, _, linear, logs = linear_feeder(tmp_path, github)

    first = feeder.feed_once()
    feeder.feed_once()

    assert [ref.ticket_id for ref in first.fed] == ["AUT-2231"] and first.blocked == 0
    assert grok_wakes(tmp_path) == []
    assert logs.count(BASE_NOTE) == 1
    assert rows(tmp_path / "orch.db")["AUT-2231"]["base_branch"] == FEATURE
    assert f"on branch `{AUT.branch}` off `{FEATURE}`" in linear.posted[AUT.linear_id][0].body


def test_intake_holds_an_open_pr_carrying_another_pr_beyond_its_base(tmp_path: Path) -> None:
    github = FakeGitHub()
    upload_only_intake(github, beyond_base=(OTHER,))
    github.pulls[(LINEAR_REPO, 1461)] = {"head": AUT.branch, "base": FEATURE}
    feeder, _, linear, logs = linear_feeder(tmp_path, github)

    report = feeder.feed_once()

    assert report.fed == () and report.blocked == 1
    row = rows(tmp_path / "orch.db")["AUT-2231"]
    assert row["waiting_reason"] == f"waiting on #1470 (branch {AUT.branch} carries its commits)"
    assert row["base_branch"] == FEATURE
    assert logs.count(BASE_NOTE) == 1
    assert linear.posted == {}


def test_a_held_branch_is_noted_again_on_each_new_head(tmp_path: Path) -> None:
    github = FakeGitHub()
    upload_only_intake(github, beyond_base=(OTHER,))
    github.pulls[(LINEAR_REPO, 1461)] = {"head": AUT.branch, "base": FEATURE}
    feeder, _, _, logs = linear_feeder(tmp_path, github)

    assert feeder.feed_once().blocked == 1
    assert feeder.feed_once().blocked == 1
    assert logs.count(BASE_NOTE) == 1
    head = "5" * 40
    github.branches[(LINEAR_REPO, AUT.branch)] = head
    github.branch_commits[(LINEAR_REPO, AUT.branch)] += (head,)
    assert feeder.feed_once().blocked == 1
    assert feeder.feed_once().blocked == 1

    assert logs.count(BASE_NOTE) == 2


def github_pr_on_a_feature_base(tmp_path: Path):
    github = FakeGitHub()
    github.issues[HOME] = [issue(205)]
    github.branches[(HOME, BRANCH)] = OWN
    github.branch_commits[(HOME, BRANCH)] = (OWN,)
    github.branches[(HOME, FEATURE)] = "6" * 40
    github.pulls[(HOME, 77)] = {"head": BRANCH, "base": FEATURE}
    feeder, _, _, _ = make_feeder(tmp_path, github=github)
    logs: list[str] = []
    feeder.log = logs.append
    assert len(feeder.feed_once().fed) == 1
    assert rows(tmp_path / "orch.db")["205"]["base_branch"] == FEATURE
    ticket = TrackedTicket(repo=HOME, ticket_id="77", factory=factory(), pr_number="77",
                           comments=(), current_head=OWN, ci={}, risk="low")
    return feeder, github, ticket, logs


def test_one_head_is_noted_once_from_intake_to_review(tmp_path: Path) -> None:
    feeder, _, ticket, logs = github_pr_on_a_feature_base(tmp_path)

    assert feeder.review_base_unless_stacked(ticket, OWN) == FEATURE
    assert feeder.review_base_unless_stacked(ticket, OWN) == FEATURE

    assert [line for line in logs if "differs from PR base" in line] == [
        f"feeder: {HOME}#205 recorded base main differs from PR base {FEATURE}; using the PR base"
    ]


def test_a_pr_retargeted_to_the_configured_base_corrects_its_row(tmp_path: Path) -> None:
    feeder, github, ticket, logs = github_pr_on_a_feature_base(tmp_path)
    github.pulls[(HOME, 77)]["base"] = "main"

    assert feeder.review_base_unless_stacked(ticket, OWN) == "main"

    assert rows(tmp_path / "orch.db")["205"]["base_branch"] == "main"
    assert logs[-1] == (
        f"feeder: {HOME}#77 recorded base {FEATURE} differs from PR base main; using the PR base"
    )


def test_a_branch_with_no_pr_is_read_against_the_recorded_base(tmp_path: Path) -> None:
    github = FakeGitHub()
    upload_only_intake(github)
    feeder, _, _, logs = linear_feeder(tmp_path, github)

    report = feeder.feed_once()

    assert report.fed == () and report.blocked == 1
    assert rows(tmp_path / "orch.db")["AUT-2231"]["waiting_reason"] == (
        f"waiting on #1400, #1452, #1470 (branch {AUT.branch} carries their commits)"
    )
    assert not [line for line in logs if "differs from PR base" in line]


def test_pull_base_reads_the_open_prs_base_ref() -> None:
    gh = RecordedGh()
    gh.route((f"{REPO_PATH}/pulls/1461",), ok({"state": "open", "base": {"ref": FEATURE}}))
    assert GitHubIntakeClient(gh).pull_base(HOME, 1461) == FEATURE


@pytest.mark.parametrize("pull", [{"state": "open"}, {"base": {}}, {"base": {"ref": "-x"}}])
def test_pull_base_refuses_an_unreadable_base(pull: dict) -> None:
    gh = RecordedGh()
    gh.route((f"{REPO_PATH}/pulls/1461",), ok(pull))
    with pytest.raises(GitHubAdapterError, match="base branch"):
        GitHubIntakeClient(gh).pull_base(HOME, 1461)


def test_intake_uses_the_tracked_pr_when_its_branch_has_two_open_prs(tmp_path: Path) -> None:
    github = FakeGitHub()
    upload_only_intake(github, beyond_base=(DEV,), dev_merge=True)
    github.pulls[(LINEAR_REPO, 1460)] = {"head": AUT.branch, "base": "dev"}
    github.pulls[(LINEAR_REPO, 1461)] = {"head": AUT.branch, "base": FEATURE}
    feeder, queue, _, logs = linear_feeder(tmp_path, github)
    dispatcher_for(tmp_path, queue, feeder)
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        connection.execute(
            "INSERT INTO ticket_sources(repo, ticket_id, source, pr_number) VALUES (?, ?, ?, ?)",
            (LINEAR_REPO, "AUT-2231", "AUT-2231", "1461"),
        )

    feeder.feed_once()
    feeder.feed_once()

    row = rows(tmp_path / "orch.db")["AUT-2231"]
    assert row["base_branch"] == FEATURE
    assert row["waiting_reason"] == f"waiting on #1460 (branch {AUT.branch} carries its commits)"
    assert logs.count(BASE_NOTE) == 1


def test_intake_finds_the_branch_pr_when_the_tracked_pr_closed(tmp_path: Path) -> None:
    github = FakeGitHub()
    upload_only_intake(github)
    github.pulls[(LINEAR_REPO, 1450)] = {"head": AUT.branch, "base": "dev", "state": "closed"}
    github.pulls[(LINEAR_REPO, 1461)] = {"head": AUT.branch, "base": FEATURE}
    feeder, queue, _, logs = linear_feeder(tmp_path, github)
    dispatcher_for(tmp_path, queue, feeder)
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        connection.execute(
            "INSERT INTO ticket_sources(repo, ticket_id, source, pr_number) VALUES (?, ?, ?, ?)",
            (LINEAR_REPO, "AUT-2231", "AUT-2231", "1450"),
        )

    report = feeder.feed_once()

    assert [ref.ticket_id for ref in report.fed] == ["AUT-2231"]
    row = rows(tmp_path / "orch.db")["AUT-2231"]
    assert (row["pr_number"], row["base_branch"]) == ("1461", FEATURE)
    assert logs.count(BASE_NOTE) == 1


RELEASE = "release+stable"


def test_a_pr_on_a_git_valid_base_outside_the_factory_names_still_holds(tmp_path: Path) -> None:
    gh = RecordedGh()
    gh.route(OPEN_PULLS, open_pulls_page(open_pull(113, [], base=RELEASE, head=B, total=101)))
    github = stacked_github()
    github.pulls[(HOME, 113)]["base"] = RELEASE
    github.branches[(HOME, RELEASE)] = A
    github.branch_commits[(HOME, RELEASE)] = (A,)
    github.open_pull_commits = GitHubIntakeClient(gh).open_pull_commits
    feeder, _, _, _ = make_feeder(tmp_path, github=github)

    report = feeder.feed_once()

    assert (report.blocked, report.errors) == (1, 0)
    assert rows(tmp_path / "orch.db")["205"]["state"] == "waiting-blocked"
    assert [json.loads(wake["detail"])["pulls"] for wake in grok_wakes(tmp_path)] == [[113]]


def test_branch_reads_accept_a_git_valid_name_and_encode_it() -> None:
    gh = RecordedGh()
    encoded = "release%2Bstable"
    gh.route(OPEN_PULLS, open_pulls_page(open_pull(113, [A], base=RELEASE, head=A)))
    gh.route((f"{REPO_PATH}/pulls/1461",), ok({"state": "open", "base": {"ref": RELEASE}}))
    gh.route((f"{REPO_PATH}/git/ref/heads/{encoded}",), ok({"object": {"sha": A}}))
    gh.route((f"{REPO_PATH}/compare/{encoded}...{BRANCH}",), ok({"total_commits": 1, "commits": [{"sha": B}]}))
    client = GitHubIntakeClient(gh)

    assert client.open_pull_commits(HOME)[113].base == RELEASE
    assert client.pull_base(HOME, 1461) == RELEASE
    assert client.branch_sha(HOME, RELEASE) == A
    assert client.ahead_commits(HOME, RELEASE, BRANCH) == (B,)


@pytest.mark.parametrize("name", ["-x", "a..b", "a b", "a:b", "a.lock", "x/", "a@{1}", "@", ""])
def test_branch_reads_refuse_a_name_github_refuses(name: str) -> None:
    client = GitHubIntakeClient(RecordedGh())
    with pytest.raises(GitHubAdapterError, match="not safe"):
        client.branch_sha(HOME, name)
    with pytest.raises(GitHubAdapterError, match="not safe"):
        client.pull_commits(HOME, name, A)


@pytest.mark.parametrize(
    ("reason", "text"),
    [
        ("not_planned", "source issue #631 closed as not_planned while PR #676 open"),
        (None, "source issue #631 closed while PR #676 open"),
    ],
)
def test_source_issue_closed_marker_round_trips(reason: str | None, text: str) -> None:
    assert source_issue_closed_reason(631, 676, reason) == text
    assert is_source_issue_closed_reason(text)
    assert not is_source_issue_closed_reason(f"{text}, says a comment")
    assert not is_source_issue_closed_reason(f"{text}\n")
    assert not is_source_issue_closed_reason("PR labelled orch:state/abandoned")


CLOSED_ISSUE = RefStatus(Progress.UNFINISHED)
OPEN_PR = RefStatus(Progress.OPEN, is_pull=True)


@pytest.mark.parametrize(
    ("source", "pull", "closed"),
    [
        (CLOSED_ISSUE, OPEN_PR, True),
        (RefStatus(Progress.DONE), OPEN_PR, True),
        (RefStatus(Progress.OPEN), OPEN_PR, False),
        (RefStatus(Progress.MISSING), OPEN_PR, False),
        (None, OPEN_PR, False),
        (replace(CLOSED_ISSUE, is_pull=True), OPEN_PR, False),
        (CLOSED_ISSUE, None, False),
        (CLOSED_ISSUE, RefStatus(Progress.OPEN), False),
        (CLOSED_ISSUE, replace(OPEN_PR, abandoned=True), False),
        (CLOSED_ISSUE, RefStatus(Progress.DONE, is_pull=True), False),
        (CLOSED_ISSUE, RefStatus(Progress.UNFINISHED, is_pull=True), False),
    ],
)
def test_closed_under_open_pull_needs_a_closed_issue_and_an_open_unlabelled_pr(
    source: RefStatus | None, pull: RefStatus | None, closed: bool
) -> None:
    assert closed_under_open_pull(source, pull) is closed


@pytest.mark.parametrize(
    ("state", "item", "wake", "split_closing", "merged", "unfinished"),
    [
        ("review", {}, "done", False, False, True),
        ("waiting-max", {}, "failed", False, False, True),
        ("review", {}, "done", False, True, False),
        ("abandoned", {}, "done", False, False, False),
        ("review", None, "done", False, False, False),
        ("review", {"waiting_reason": "PR labelled orch:state/abandoned"}, "done", False, False, False),
        ("review", {"tracker": "linear"}, "done", False, False, False),
        ("review", {"state": "done"}, "done", False, False, False),
        ("review", {}, "queued", False, False, True),
        ("plan-check", {}, "done", True, False, False),
    ],
    ids=["closed-source", "failed-wake", "merged", "terminal", "no-row", "other-reason", "linear",
         "row-not-retired", "wake-queued", "split-closing"],
)
def test_open_pr_abandon_needs_a_retired_closed_source_row(
    tmp_path: Path, state: str, item: dict | None, wake: str, split_closing: bool,
    merged: bool, unfinished: bool,
) -> None:
    _, queue, _, _ = make_feeder(tmp_path)
    dispatcher = dispatcher_for(tmp_path, queue)
    dispatcher.plan.closing_split = lambda ticket: split_closing
    job = queue.enqueue(
        JobRequest(repo=HOME, ticket_id="77", action="blocked", recipient="grok",
                   source_comment_id="feeder-closed-issue:205:77", timeout_seconds=600),
        dedupe_key="wake",
    )
    row = {"tracker": "github", "state": "abandoned",
           "waiting_reason": source_issue_closed_reason(205, 77, "not_planned"), **(item or {})}
    with queue.connect() as connection:
        connection.execute("UPDATE jobs SET state = ? WHERE id = ?", (wake, job.id))
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state, gate_count, stuck)"
            " VALUES (?, '77', ?, 0, 0)", (HOME, state),
        )
        if item is not None:
            connection.execute(
                "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk,"
                " issue_created_at, pr_number, ticket_id, first_seen_at, seen_at, waiting_reason)"
                " VALUES (?, '205', ?, 't', 'claude', ?, 'low', 1, '77', '77', 1, 1, ?)",
                (HOME, row["tracker"], row["state"], row["waiting_reason"]),
            )
    ticket = TrackedTicket(repo=HOME, ticket_id="77", factory=factory(), pr_number="77",
                           comments=(), current_head=A, ci={}, risk="low", merged=merged)

    assert dispatcher._closed_unfinished(ticket) is unfinished
