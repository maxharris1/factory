from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib import merged_sources
from lib.dispatcher import Comment, TicketRef, TrackedTicket
from lib.followups import split_comment
from lib.github_actions import GhResult
from lib.poll_source import LivePollSource
from tests.test_dispatcher import factory
from tests.test_feeder import (
    FACTORY_MD,
    GITHUB_ORCH,
    FakeGitHub,
    FeederSource,
    dispatcher_for,
    make_feeder,
    rows,
)
from tests.test_feeder import issue as intake_issue
from tests.test_live_poll import FACTORY as LIVE_FACTORY
from tests.test_live_poll import FakeGh
from tests.test_live_poll import config as live_config

REPO = "owner/app"
ISSUE = 11
PR = 501
START = 10_000.0
DEV_ORCH = GITHUB_ORCH.replace("factory_ref: main", "factory_ref: dev")
DEV_FACTORY_MD = FACTORY_MD.replace("base_branch: main", "base_branch: dev")


def board(tmp_path: Path, *, state: str = "open", dev: bool = False):
    clock = [START]
    github = FakeGitHub()
    github.clock = lambda: clock[0]
    github.filed[(REPO, ISSUE)] = {
        "title": "Ticket", "body": "x\n", "state": state, "labels": ("factory:ready",),
    }
    feeder, queue, github, _ = make_feeder(
        tmp_path,
        github=github,
        now=clock,
        orch=DEV_ORCH if dev else GITHUB_ORCH,
        factory_text=DEV_FACTORY_MD if dev else FACTORY_MD,
    )
    return feeder, queue, github, clock


def merge(queue, github: FakeGitHub, *, into: str, issue: int = ISSUE, pr: int = PR) -> None:
    """The factory saw PR merge into `into`; its source issue is `issue`."""
    github.pulls[(REPO, pr)] = {"head": f"factory/issue-{issue}", "base": into, "merged": True}
    with queue.connect() as connection:
        merged_sources.record(connection, REPO, str(pr), f"#{issue}", START)


def poll(feeder, clock: list[float]) -> None:
    clock[0] += 60
    feeder.feed_once()


def writes(github: FakeGitHub) -> list[str]:
    return [call for call in github.calls if call.startswith(("close:", "unlabel:"))]


def issue(github: FakeGitHub, number: int = ISSUE) -> dict:
    return github.filed[(REPO, number)]


def unsettled(queue) -> list[tuple[int, int]]:
    with queue.connect() as connection:
        return merged_sources.pending(connection, REPO)


def test_a_merge_into_a_non_default_base_closes_the_issue_and_strips_the_label(
    tmp_path: Path,
) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    merge(queue, github, into="dev")

    poll(feeder, clock)

    assert writes(github) == [f"unlabel:{REPO}#{ISSUE}:factory:ready", f"close:{REPO}#{ISSUE}"]
    assert issue(github)["state"] == "closed"
    assert issue(github)["reason"] == "completed"
    assert "factory:ready" not in issue(github)["labels"]
    assert unsettled(queue) == []


def test_an_issue_github_already_closed_is_not_closed_again(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, state="closed")
    merge(queue, github, into="main")

    poll(feeder, clock)
    assert writes(github) == [f"unlabel:{REPO}#{ISSUE}:factory:ready"]

    github.calls.clear()
    poll(feeder, clock)
    assert writes(github) == []


def test_an_issue_without_the_label_still_closes(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path)
    issue(github)["labels"] = ()
    merge(queue, github, into="main")

    poll(feeder, clock)

    assert issue(github)["state"] == "closed"


def test_a_failed_close_retries_next_poll(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    github.fail["close"] = 1
    merge(queue, github, into="dev")

    poll(feeder, clock)
    assert issue(github)["state"] == "open"
    assert unsettled(queue) == [(PR, ISSUE)]

    poll(feeder, clock)
    assert issue(github)["state"] == "closed"
    assert [call for call in github.calls if call.startswith("close:")] == [f"close:{REPO}#{ISSUE}"]

    poll(feeder, clock)
    assert [call for call in github.calls if call.startswith("close:")] == [f"close:{REPO}#{ISSUE}"]


def test_a_failed_unlabel_retries_next_poll(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    github.fail["unlabel"] = 1
    merge(queue, github, into="dev")

    poll(feeder, clock)
    assert issue(github)["state"] == "open"
    assert issue(github)["labels"] == ("factory:ready",)

    poll(feeder, clock)
    assert issue(github)["state"] == "closed"
    assert "factory:ready" not in issue(github)["labels"]


def test_a_stacked_child_merged_into_its_parent_branch_leaves_the_issue_open(
    tmp_path: Path,
) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    merge(queue, github, into="factory/issue-10")

    poll(feeder, clock)
    poll(feeder, clock)

    assert writes(github) == []
    assert issue(github)["state"] == "open"
    assert unsettled(queue) == []


def fed_row(queue, *, base: str, stack_parent: str | None) -> None:
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk, "
            "issue_created_at, first_seen_at, seen_at, ticket_id, pr_number, base_branch, "
            "stack_parent_branch) "
            "VALUES (?, ?, 'github', 'Ticket', 'claude', 'done', 'high', 1, 1, 1, ?, ?, ?, ?)",
            (REPO, str(ISSUE), str(PR), str(PR), base, stack_parent),
        )


def test_a_pr_retargeted_to_a_stack_parent_before_merging_leaves_the_issue_open(
    tmp_path: Path,
) -> None:
    feeder, queue, github, clock = board(tmp_path)
    fed_row(queue, base="main", stack_parent=None)
    merge(queue, github, into="factory/issue-6")

    poll(feeder, clock)

    assert writes(github) == []
    assert issue(github)["state"] == "open"


def test_a_stacked_pr_retargeted_to_the_base_before_merging_closes_the_issue(
    tmp_path: Path,
) -> None:
    feeder, queue, github, clock = board(tmp_path)
    fed_row(queue, base="factory/issue-6", stack_parent="factory/issue-6")
    merge(queue, github, into="main")

    poll(feeder, clock)

    assert issue(github)["state"] == "closed"
    assert issue(github)["labels"] == ()


def split_part(parent: int, part: int) -> str:
    return f"Split from #{parent}.\n\n<!-- orch-split plan=77 part={part} -->\n"


def test_a_split_parent_whose_old_pr_merges_closes_only_with_its_parts(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path)
    github.filed[(REPO, 12)] = {
        "title": "Part 1", "body": split_part(ISSUE, 1), "state": "closed",
        "reason": "completed", "labels": (), "closed_at": START,
    }
    github.filed[(REPO, 13)] = {
        "title": "Part 2", "body": split_part(ISSUE, 2), "state": "open",
        "labels": ("factory:ready",),
    }
    merge(queue, github, into="main")

    poll(feeder, clock)
    poll(feeder, clock)

    assert issue(github)["state"] == "open"
    assert f"close:{REPO}#{ISSUE}" not in github.calls
    assert unsettled(queue) == []

    clock[0] += 60
    github.filed[(REPO, 13)].update(state="closed", reason="completed", closed_at=clock[0])
    poll(feeder, clock)

    assert issue(github)["state"] == "closed"
    assert issue(github)["reason"] == "completed"


# --- every merge the dispatcher sees records the source --------------------


def tracked(*, merged: bool = False) -> TrackedTicket:
    return TrackedTicket(
        repo=REPO,
        ticket_id=str(PR),
        factory=replace(factory(), base_branch="dev"),
        comments=(),
        current_head="b" * 40,
        ci={},
        risk="low",
        pr_number=str(PR),
        pr_base="dev",
        source_issue=f"#{ISSUE}",
        merged=merged,
    )


def test_an_observed_merge_of_a_pr_the_feeder_never_fed_closes_its_source(
    tmp_path: Path,
) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    github.pulls[(REPO, PR)] = {"head": "topic", "base": "dev", "merged": True}

    dispatcher.record_terminal(REPO, str(PR), "merged", tracked())
    poll(feeder, clock)

    assert rows(queue.path) == {}
    assert issue(github)["state"] == "closed"
    assert "factory:ready" not in issue(github)["labels"]


def test_a_merge_seen_without_a_ticket_uses_the_recorded_source(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    github.pulls[(REPO, PR)] = {"head": "topic", "base": "dev", "merged": True}
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO ticket_sources (repo, ticket_id, source, pr_number) VALUES (?, ?, ?, ?)",
            (REPO, str(PR), f"#{ISSUE}", str(PR)),
        )

    dispatcher.record_terminal(REPO, str(PR), "merged")
    poll(feeder, clock)

    assert issue(github)["state"] == "closed"


def test_a_merge_recorded_before_the_upgrade_is_never_closed(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    github.pulls[(REPO, PR)] = {"head": "topic", "base": "dev", "merged": True}
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state, gate_count, stuck) "
            "VALUES (?, ?, 'merged', 0, 0)",
            (REPO, str(PR)),
        )
        connection.execute(f"DROP TABLE IF EXISTS {merged_sources.TABLE}")

    dispatcher.record_terminal(REPO, str(PR), "merged", tracked())
    poll(feeder, clock)

    assert writes(github) == []
    assert issue(github)["state"] == "open"


class MergedOnDiscovery(FeederSource):
    """The PR the feeder opened is already merged when the poll first reads it."""

    def _ticket(self, ref: TicketRef) -> TrackedTicket | None:
        ticket = super()._ticket(ref)
        return None if ticket is None else replace(ticket, merged=True)


def test_a_pr_merged_before_tracking_closes_its_source(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    github.issues[REPO] = [intake_issue(ISSUE)]

    dispatcher.poll_once(MergedOnDiscovery(github))
    assert rows(queue.path)[str(ISSUE)]["error"] == "merged before tracking"
    github.pulls[(REPO, PR)]["merged"] = True
    github.issues[REPO] = []
    poll(feeder, clock)

    assert issue(github)["state"] == "closed"
    assert issue(github)["reason"] == "completed"


def test_an_interrupted_feed_whose_pr_merges_closes_its_source(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    github.issues[REPO] = [intake_issue(ISSUE)]
    github.fail["labels"] = 1

    poll(feeder, clock)
    assert rows(queue.path)[str(ISSUE)]["pr_number"] == str(PR)
    github.pulls[(REPO, PR)]["merged"] = True
    poll(feeder, clock)
    assert rows(queue.path)[str(ISSUE)]["error"] == f"PR #{PR} is merged"
    github.issues[REPO] = []
    poll(feeder, clock)

    assert issue(github)["state"] == "closed"


def merged_before_the_upgrade(queue) -> None:
    """The dispatcher recorded PR's merge before merged_sources existed."""
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state, gate_count, stuck) "
            "VALUES (?, ?, 'merged', 0, 0)",
            (REPO, str(PR)),
        )
        connection.execute(f"DROP TABLE IF EXISTS {merged_sources.TABLE}")


@pytest.mark.parametrize("listed", [False, True], ids=["left-intake", "still-in-intake"])
def test_an_interrupted_feed_merged_before_the_upgrade_retires_without_closing_its_source(
    tmp_path: Path, listed: bool
) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    dispatcher_for(tmp_path, queue, feeder=feeder)
    github.issues[REPO] = [intake_issue(ISSUE)]
    github.fail["labels"] = 1
    poll(feeder, clock)
    assert rows(queue.path)[str(ISSUE)]["pr_number"] == str(PR)
    github.pulls[(REPO, PR)]["merged"] = True
    merged_before_the_upgrade(queue)
    if not listed:
        github.issues[REPO] = []

    for _ in range(3):
        poll(feeder, clock)

    assert rows(queue.path)[str(ISSUE)]["state"] == "closed"
    assert unsettled(queue) == []
    assert writes(github) == []
    assert issue(github)["state"] == "open"


def test_the_table_holds_only_numeric_same_repo_sources(tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "x.db")
    merged_sources.record(connection, REPO, "501", "AUT-7", START)
    merged_sources.record(connection, REPO, "501", "#501", START)
    merged_sources.record(connection, REPO, None, "#11", START)
    assert merged_sources.pending(connection, REPO) == []


# --- the merged PR's own payload names its source -------------------------


def merged_pull_payload(head: str) -> str:
    return json.dumps(
        {
            "number": PR,
            "merged": True,
            "title": "Ship it",
            "body": "Closes acme/widgets#11\n",
            "html_url": f"https://github.com/acme/widgets/pull/{PR}",
            "head": {"sha": head, "ref": "topic"},
            "base": {"ref": "dev", "sha": "c" * 40},
        }
    )


def live_source(sink) -> tuple[LivePollSource, FakeGh]:
    gh = FakeGh(LIVE_FACTORY.format(tickets="github", ship="merge"))
    gh.issues = [{"number": PR, "pull_request": {}, "labels": [{"name": "orch:state/intake"}]}]

    def runner(argv, timeout):
        if f"repos/acme/widgets/pulls/{PR}" in argv:
            return GhResult(0, merged_pull_payload(gh.head), "")
        return gh(argv, timeout)

    return LivePollSource(live_config(), gh_runner=runner, terminal_sink=sink), gh


def settle_through_the_dispatcher(tmp_path: Path, seen: list[TrackedTicket]) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    github.pulls[(REPO, PR)] = {"head": "topic", "base": "dev", "merged": True}
    assert [ticket.source_issue for ticket in seen] == [f"#{ISSUE}"]

    dispatcher.record_terminal(REPO, str(PR), "merged", replace(seen[0], repo=REPO))
    for _ in range(3):
        poll(feeder, clock)

    assert issue(github)["state"] == "closed"
    assert issue(github)["reason"] == "completed"
    assert "factory:ready" not in issue(github)["labels"]
    assert unsettled(queue) == []


def test_a_tracked_pr_merged_externally_with_no_recorded_source_closes_its_source(
    tmp_path: Path,
) -> None:
    seen: list[TrackedTicket] = []
    source, _ = live_source(lambda repo, ticket_id, state, ticket: seen.append(ticket))

    assert source.tracked_tickets((TicketRef("acme/widgets", str(PR), "github"),)) == ()

    settle_through_the_dispatcher(tmp_path, seen)


def test_a_pr_merged_between_listing_and_detail_closes_its_source(tmp_path: Path) -> None:
    seen: list[TrackedTicket] = []
    source, _ = live_source(lambda repo, ticket_id, state, ticket: seen.append(ticket))
    source.begin_cycle()

    assert source.github_candidates("orch:state/") == ()
    source.end_cycle()

    settle_through_the_dispatcher(tmp_path, seen)


def test_a_fed_parent_split_by_a_trusted_comment_stays_open_while_search_lags(
    tmp_path: Path,
) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    fed_row(queue, base="dev", stack_parent=None)
    github.posted[(REPO, ISSUE)] = [
        Comment("c-1", "maxharris1", "Split into #12 and #13.", START)
    ]
    for number, part in ((12, 1), (13, 2)):
        github.filed[(REPO, number)] = {
            "title": f"Part {part}", "body": split_part(ISSUE, part), "state": "open",
            "labels": ("factory:ready",),
        }
    github.split_children = lambda repo, parent: ()
    merge(queue, github, into="dev")

    poll(feeder, clock)

    assert writes(github) == []
    assert issue(github)["state"] == "open"
    assert issue(github)["labels"] == ("factory:ready",)


def test_a_parent_split_on_an_earlier_pr_of_its_branch_stays_open_when_the_replacement_merges(
    tmp_path: Path,
) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    fed_row(queue, base="dev", stack_parent=None)
    with queue.connect() as connection:
        connection.execute(
            "UPDATE feeder_items SET branch = ? WHERE repo = ? AND issue = ?",
            (f"factory/issue-{ISSUE}", REPO, str(ISSUE)),
        )
    github.pulls[(REPO, 500)] = {"head": f"factory/issue-{ISSUE}", "base": "dev", "state": "closed"}
    github.posted[(REPO, 500)] = [Comment("c-1", "maxharris1", split_comment("77", (12, 13)), START)]
    for number, part in ((12, 1), (13, 2)):
        github.filed[(REPO, number)] = {
            "title": f"Part {part}", "body": split_part(ISSUE, part), "state": "open",
            "labels": ("factory:ready",),
        }
    github.split_children = lambda repo, parent: ()
    merge(queue, github, into="dev")

    poll(feeder, clock)

    assert writes(github) == []
    assert issue(github)["state"] == "open"
    assert issue(github)["labels"] == ("factory:ready",)
    assert unsettled(queue) == []


def test_a_split_parent_never_fed_is_found_through_its_default_branch_pulls(
    tmp_path: Path,
) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    github.pulls[(REPO, 500)] = {"head": f"factory/issue-{ISSUE}", "base": "dev", "state": "closed"}
    github.posted[(REPO, 500)] = [Comment("c-1", "maxharris1", split_comment("77", (12, 13)), START)]
    github.split_children = lambda repo, parent: ()
    merge(queue, github, into="dev")
    github.pulls[(REPO, PR)]["head"] = "topic"

    poll(feeder, clock)

    assert writes(github) == []
    assert issue(github)["state"] == "open"


def interrupted_feed_leaves_intake(
    tmp_path: Path, *, dev: bool = False, refused: bool = False, split_parent: bool = False,
    **pull: object,
):
    """The labels call fails after PR is recorded; the PR then lands and the issue leaves intake."""
    feeder, queue, github, clock = board(tmp_path, dev=dev)
    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    github.issues[REPO] = [intake_issue(ISSUE)]
    github.fail["labels"] = 1

    dispatcher.poll_once(FeederSource(github))
    assert rows(queue.path)[str(ISSUE)]["state"] == "error"
    assert rows(queue.path)[str(ISSUE)]["pr_number"] == str(PR)
    if refused:
        config = feeder.config
        feeder.config = replace(config, refused_harnesses=("claude",))
        clock[0] += 60
        dispatcher.poll_once(FeederSource(github))
        assert rows(queue.path)[str(ISSUE)]["state"] == "waiting-blocked"
        assert rows(queue.path)[str(ISSUE)]["pr_number"] == str(PR)
        feeder.config = config
    if split_parent:
        with sqlite3.connect(queue.path) as connection:
            connection.execute(
                "UPDATE feeder_items SET state = 'split-parent' WHERE issue = ?", (str(ISSUE),)
            )
    github.pulls[(REPO, PR)].update(pull)
    if pull.get("merged") and not dev:
        issue(github).update(state="closed", reason="completed")
    github.issues[REPO] = []
    for _ in range(3):
        clock[0] += 60
        dispatcher.poll_once(FeederSource(github))
    return queue, github


def test_an_interrupted_feed_whose_source_left_intake_before_the_merge_settles_it(
    tmp_path: Path,
) -> None:
    queue, github = interrupted_feed_leaves_intake(tmp_path, merged=True)

    row = rows(queue.path)[str(ISSUE)]
    assert (row["state"], row["error"]) == ("closed", f"PR #{PR} is merged")
    assert unsettled(queue) == []
    assert "factory:ready" not in issue(github)["labels"]
    assert writes(github) == [f"unlabel:{REPO}#{ISSUE}:factory:ready"]


def test_an_interrupted_feed_merged_into_a_non_default_base_closes_its_source(
    tmp_path: Path,
) -> None:
    queue, github = interrupted_feed_leaves_intake(tmp_path, dev=True, merged=True)

    assert rows(queue.path)[str(ISSUE)]["state"] == "closed"
    assert unsettled(queue) == []
    assert (issue(github)["state"], issue(github)["reason"]) == ("closed", "completed")
    assert "factory:ready" not in issue(github)["labels"]


def test_an_interrupted_feed_whose_pr_closed_unmerged_after_leaving_intake_writes_nothing(
    tmp_path: Path,
) -> None:
    queue, github = interrupted_feed_leaves_intake(tmp_path, state="closed")

    row = rows(queue.path)[str(ISSUE)]
    assert (row["state"], row["error"]) == ("closed", f"PR #{PR} is closed")
    assert unsettled(queue) == []
    assert writes(github) == []


def test_an_interrupted_feed_whose_pr_is_open_after_leaving_intake_is_left_alone(
    tmp_path: Path,
) -> None:
    queue, github = interrupted_feed_leaves_intake(tmp_path)

    assert rows(queue.path)[str(ISSUE)]["state"] == "error"
    assert writes(github) == []


def test_a_refused_feed_whose_source_left_intake_before_the_merge_settles_it(
    tmp_path: Path,
) -> None:
    queue, github = interrupted_feed_leaves_intake(tmp_path, refused=True, merged=True)

    row = rows(queue.path)[str(ISSUE)]
    assert (row["state"], row["error"]) == ("closed", f"PR #{PR} is merged")
    assert unsettled(queue) == []
    assert "factory:ready" not in issue(github)["labels"]
    assert writes(github) == [f"unlabel:{REPO}#{ISSUE}:factory:ready"]


def test_a_split_parent_row_is_not_settled_from_its_own_closed_pr(tmp_path: Path) -> None:
    queue, github = interrupted_feed_leaves_intake(tmp_path, split_parent=True, state="closed")

    assert rows(queue.path)[str(ISSUE)]["state"] == "split-parent"
    assert writes(github) == []
