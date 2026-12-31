from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from markdown_it import MarkdownIt

import lib.queue
from lib.dispatch import bookkeeping
from lib.dispatch.bookkeeping import LockLedger
from lib.feeder import IntakeIssue, IssueRecord, _pull_body
from lib.intake_live import GitHubIntakeClient
from tests.test_feeder import FakeGitHub, FeederSource, dispatcher_for, issue, make_feeder, rows
from tests.test_feeder_gates import OPEN_PULL, ref
from tests.test_feeder_retire import COMPLETED, NOT_PLANNED, closed_issue_wakes
from tests.test_poll_lock_defer import hold_lock
from tests.test_github_actions import RecordedGh
from tests.test_intake_live import ok, reference, search, timeline

REPO = "owner/app"
PARENT = 10
START = 10_000.0


def auto_part(part: int) -> str:
    return (
        f"Split from #{PARENT} (plan https://github.com/{REPO}/pull/9#issuecomment-77).\n\n"
        "Risk: high\n\n## Acceptance criteria\n\n- ac-1: x.\n\n"
        f"<!-- orch-split plan=77 part={part} -->\n"
    )


FOLLOW_UP = f"Found while building #12.\n\nSplit from #{PARENT}\n\n## Acceptance criteria\n\n- ac-1: y.\n"


def board(tmp_path: Path, parts: dict[int, str]):
    clock = [START]
    github = FakeGitHub()
    github.clock = lambda: clock[0]
    github.filed[(REPO, PARENT)] = {
        "title": "Parent", "body": "The big ticket.\n", "state": "open",
        "labels": ("factory:ready", "orch:state/abandoned"),
    }
    for number, body in parts.items():
        github.filed[(REPO, number)] = {
            "title": f"Part {number}", "body": body, "state": "open", "labels": ("factory:ready",),
        }
    feeder, queue, github, _ = make_feeder(tmp_path, github=github, now=clock)
    feeder.feed_once()
    return feeder, queue, github, clock


def close(github: FakeGitHub, clock: list[float], number: int, reason: str = "completed") -> None:
    clock[0] += 60
    github.filed[(REPO, number)].update(state="closed", reason=reason, closed_at=clock[0])


def poll(feeder, clock: list[float]) -> None:
    clock[0] += 60
    feeder.feed_once()


def parent(github: FakeGitHub) -> dict:
    return github.filed[(REPO, PARENT)]


def parent_comments(github: FakeGitHub) -> list[str]:
    return [comment.body for comment in github.posted.get((REPO, PARENT), [])]


def writes(github: FakeGitHub) -> list[str]:
    return [call for call in github.calls if call.startswith(("close:", "unlabel:"))]


def test_parent_closes_only_on_the_last_part_and_loses_its_labels(tmp_path: Path) -> None:
    feeder, _, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})

    close(github, clock, 11)
    poll(feeder, clock)

    assert parent(github)["state"] == "open"
    assert parent(github)["labels"] == ("factory:ready", "orch:state/abandoned")
    assert parent_comments(github) == []

    close(github, clock, 12)
    poll(feeder, clock)

    assert parent(github)["state"] == "closed"
    assert parent(github)["reason"] == "completed"
    assert "factory:ready" not in parent(github)["labels"]
    assert "orch:state/abandoned" not in parent(github)["labels"]
    [comment] = parent_comments(github)
    assert "#11" in comment and "#12" in comment and "merged" in comment


def test_an_open_follow_up_keeps_the_parent_open_until_it_closes(tmp_path: Path) -> None:
    feeder, _, github, clock = board(
        tmp_path, {11: auto_part(1), 12: auto_part(2), 13: FOLLOW_UP}
    )

    close(github, clock, 11)
    close(github, clock, 12)
    poll(feeder, clock)

    assert parent(github)["state"] == "open"
    assert parent_comments(github) == []

    close(github, clock, 13)
    poll(feeder, clock)

    assert parent(github)["state"] == "closed"
    assert parent(github)["reason"] == "completed"
    [comment] = parent_comments(github)
    assert "#13" in comment


def test_a_poll_reads_closed_issues_without_a_markdown_parse(tmp_path: Path, monkeypatch) -> None:
    feeder, _, github, clock = board(tmp_path, {11: auto_part(1)})
    github.filed[(REPO, 50)] = {
        "title": "Unrelated", "body": "Unrelated.\n", "state": "open", "labels": (),
    }
    close(github, clock, 11)
    close(github, clock, 50)

    parsed: list[str] = []
    parse = MarkdownIt.parse
    monkeypatch.setattr(
        MarkdownIt, "parse", lambda self, src, env=None: parsed.append(src) or parse(self, src, env)
    )
    poll(feeder, clock)

    assert parent(github)["state"] == "closed"
    assert not {auto_part(1), "Unrelated.\n"} & set(parsed)


def test_a_part_closed_not_planned_keeps_the_parent_open(tmp_path: Path) -> None:
    feeder, _, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})

    close(github, clock, 11, reason="not_planned")
    close(github, clock, 12)
    poll(feeder, clock)

    assert parent(github)["state"] == "open"
    assert writes(github) == []


def test_a_part_merged_in_orch_counts_as_done(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})
    with queue.connect() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS ticket_state "
            "(repo TEXT NOT NULL, ticket_id TEXT NOT NULL, workflow_state TEXT, "
            "PRIMARY KEY (repo, ticket_id))"
        )
        connection.execute(
            "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk, "
            "issue_created_at, first_seen_at, seen_at, ticket_id, pr_number) "
            "VALUES (?, '11', 'github', 'Part 11', 'claude', 'done', 'high', 1, 1, 1, '501', '501')",
            (REPO,),
        )
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, '501', 'merged')",
            (REPO,),
        )

    close(github, clock, 12)
    poll(feeder, clock)

    assert parent(github)["state"] == "closed"


def merge_in_orch(queue, issue: int) -> None:
    with queue.connect() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS ticket_state "
            "(repo TEXT NOT NULL, ticket_id TEXT NOT NULL, workflow_state TEXT, "
            "PRIMARY KEY (repo, ticket_id))"
        )
        connection.execute(
            "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk, "
            "issue_created_at, first_seen_at, seen_at, ticket_id, pr_number) "
            "VALUES (?, ?, 'github', 'Part', 'claude', 'done', 'high', 1, 1, 1, ?, ?)",
            (REPO, str(issue), str(issue + 490), str(issue + 490)),
        )
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, ?, 'merged')",
            (REPO, str(issue + 490)),
        )


def test_parts_merged_in_orch_whose_issues_stay_open_close_the_parent(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})
    poll(feeder, clock)

    merge_in_orch(queue, 11)
    poll(feeder, clock)
    assert parent(github)["state"] == "open"

    merge_in_orch(queue, 12)
    poll(feeder, clock)

    assert github.filed[(REPO, 11)]["state"] == github.filed[(REPO, 12)]["state"] == "open"
    assert parent(github)["state"] == "closed"
    assert "factory:ready" not in parent(github)["labels"]
    poll(feeder, clock)
    assert [call for call in github.calls if call.startswith("issue-record:")] == [
        f"issue-record:{REPO}#11", f"issue-record:{REPO}#12",
    ]


def test_a_follow_up_merged_after_its_siblings_closed_long_ago_closes_the_parent(
    tmp_path: Path,
) -> None:
    feeder, queue, github, clock = board(tmp_path, {11: auto_part(1), 12: FOLLOW_UP})
    close(github, clock, 11)
    for _ in range(5):
        poll(feeder, clock)
    assert parent(github)["state"] == "open"

    merge_in_orch(queue, 12)
    poll(feeder, clock)

    assert parent(github)["state"] == "closed"


def test_a_stale_open_sibling_is_rechecked_until_the_parent_closes(tmp_path: Path) -> None:
    feeder, _, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})
    close(github, clock, 11)
    for _ in range(4):
        poll(feeder, clock)
    fresh = github.split_children
    github.split_children = lambda repo, number: tuple(
        replace(child, state="open", reason=None) if child.number == 11 else child
        for child in fresh(repo, number)
    )
    close(github, clock, 12)
    for _ in range(4):
        poll(feeder, clock)
    assert parent(github)["state"] == "open"

    github.split_children = fresh
    searches = sum(call.startswith("split-children:") for call in github.calls)
    for _ in range(2):
        poll(feeder, clock)

    assert parent(github)["state"] == "closed"
    assert sum(call.startswith("split-children:") for call in github.calls) == searches + 1


def test_a_parent_waiting_on_a_follow_up_is_searched_at_most_every_two_minutes(
    tmp_path: Path,
) -> None:
    feeder, _, github, clock = board(tmp_path, {11: auto_part(1), 12: FOLLOW_UP})
    close(github, clock, 11)
    poll(feeder, clock)
    searches = sum(call.startswith("split-children:") for call in github.calls)

    for _ in range(10):
        clock[0] += 30
        feeder.feed_once()

    assert sum(call.startswith("split-children:") for call in github.calls) == searches + 2
    assert parent(github)["state"] == "open"


def done(number: int) -> dict:
    return {"number": number, "body": auto_part(number - 10), "state": "closed",
            "state_reason": "completed", "user": {"login": "maxharris1"}}


def test_an_open_follow_up_the_search_index_misses_keeps_the_parent_open(
    tmp_path: Path,
) -> None:
    feeder, _, github, clock = board(
        tmp_path, {11: auto_part(1), 12: auto_part(2), 13: FOLLOW_UP}
    )
    gh = RecordedGh()
    gh.route(search(PARENT), ok(
        {"total_count": 2, "incomplete_results": False, "items": [done(11), done(12)]}
    ))
    gh.route(timeline(PARENT), ok([
        reference(11, auto_part(1), "closed", "completed"),
        reference(12, auto_part(2), "closed", "completed"),
        reference(13, FOLLOW_UP, user={"login": "maxharris1"}),
    ]))
    github.split_children = GitHubIntakeClient(gh).split_children
    close(github, clock, 11)
    close(github, clock, 12)
    poll(feeder, clock)

    assert parent(github)["state"] == "open"
    assert writes(github) == []


def test_the_closer_never_needs_fixes_parent_in_a_part(tmp_path: Path) -> None:
    part = IntakeIssue(
        repo=REPO, tracker="github", key="11", title="Part 11", body=auto_part(1),
        labels=("factory:ready",), created_at=1.0, applied_by="maxharris1",
        url=f"https://github.com/{REPO}/issues/11",
    )
    assert _pull_body(part).splitlines()[0] == "Fixes #11"
    assert f"#{PARENT}" not in _pull_body(part)

    feeder, _, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})
    for number in (11, 12):
        assert "Fixes" not in github.filed[(REPO, number)]["body"]
        close(github, clock, number)
    poll(feeder, clock)

    assert parent(github)["state"] == "closed"


def test_rerunning_the_closer_after_the_parent_closed_writes_nothing(tmp_path: Path) -> None:
    feeder, _, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})
    close(github, clock, 11)
    close(github, clock, 12)
    poll(feeder, clock)
    done = writes(github)
    assert parent(github)["state"] == "closed"

    poll(feeder, clock)
    poll(feeder, clock)

    assert writes(github) == done
    assert len(parent_comments(github)) == 1


def test_a_parent_already_closed_by_hand_is_left_alone(tmp_path: Path) -> None:
    feeder, _, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})
    parent(github).update(state="closed", reason="completed", closed_at=START)

    close(github, clock, 11)
    close(github, clock, 12)
    poll(feeder, clock)

    assert writes(github) == []
    assert parent_comments(github) == []
    assert parent(github)["labels"] == ("factory:ready", "orch:state/abandoned")


def test_a_failed_write_retries_next_poll_and_comments_once(tmp_path: Path) -> None:
    feeder, _, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})
    close(github, clock, 11)
    close(github, clock, 12)
    github.fail["unlabel"] = 1

    poll(feeder, clock)
    assert parent(github)["state"] == "open"

    clock[0] += 3600
    feeder.feed_once()

    assert parent(github)["state"] == "closed"
    assert len(parent_comments(github)) == 1
    assert "factory:ready" not in parent(github)["labels"]


def test_parts_closed_before_the_first_poll_never_trigger(tmp_path: Path) -> None:
    clock = [START]
    github = FakeGitHub()
    github.clock = lambda: clock[0]
    github.filed[(REPO, PARENT)] = {
        "title": "Parent", "body": "x\n", "state": "open", "labels": ("factory:ready",),
    }
    github.filed[(REPO, 11)] = {
        "title": "Part", "body": auto_part(1), "state": "closed", "reason": "completed",
        "closed_at": START - 86_400, "labels": (),
    }
    feeder, _, github, _ = make_feeder(tmp_path, github=github, now=clock)

    feeder.feed_once()
    poll(feeder, clock)

    assert parent(github)["state"] == "open"
    assert not any(call.startswith("split-children:") for call in github.calls)


def fresh_board_with_an_old_part_and_an_open_follow_up(tmp_path: Path):
    clock = [START]
    github = FakeGitHub()
    github.clock = lambda: clock[0]
    github.filed[(REPO, PARENT)] = {
        "title": "Parent", "body": "x\n", "state": "open", "labels": ("factory:ready",),
    }
    github.filed[(REPO, 11)] = {
        "title": "Part", "body": auto_part(1), "state": "closed", "reason": "completed",
        "closed_at": START - 86_400, "labels": (),
    }
    github.filed[(REPO, 12)] = {
        "title": "Follow-up", "body": FOLLOW_UP, "state": "open", "labels": ("factory:ready",),
    }
    feeder, queue, github, _ = make_feeder(tmp_path, github=github, now=clock)
    feeder.feed_once()
    return feeder, queue, github, clock


def test_a_follow_up_merged_right_after_a_fresh_start_closes_the_parent(tmp_path: Path) -> None:
    feeder, queue, github, clock = fresh_board_with_an_old_part_and_an_open_follow_up(tmp_path)

    merge_in_orch(queue, 12)
    for _ in range(5):
        poll(feeder, clock)

    assert github.filed[(REPO, 12)]["state"] == "open"
    assert parent(github)["state"] == "closed"


def test_a_follow_up_merged_after_a_locked_first_poll_closes_the_parent(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(lib.queue, "BUSY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(bookkeeping, "BOOKKEEPING_BUSY_SECONDS", 0.01)
    monkeypatch.setattr(bookkeeping, "time", SimpleNamespace(sleep=lambda seconds: None))
    clock = [START]
    github = FakeGitHub()
    github.clock = lambda: clock[0]
    github.filed[(REPO, PARENT)] = {
        "title": "Parent", "body": "x\n", "state": "open", "labels": ("factory:ready",),
    }
    github.filed[(REPO, 11)] = {
        "title": "Part", "body": auto_part(1), "state": "closed", "reason": "completed",
        "closed_at": START - 86_400, "labels": (),
    }
    github.filed[(REPO, 12)] = {
        "title": "Follow-up", "body": FOLLOW_UP, "state": "open", "labels": ("factory:ready",),
    }
    github.issues[REPO] = [issue(12, body=FOLLOW_UP)]
    feeder, queue, github, _ = make_feeder(tmp_path, github=github, now=clock)
    lock = hold_lock(queue.path)
    read_mains = feeder._main_reads

    def release_then_read(contexts):
        lock.execute("ROLLBACK")
        return read_mains(contexts)

    feeder._main_reads = release_then_read
    assert len(feeder.feed_once().fed) == 1
    del feeder._main_reads

    with queue.connect() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS ticket_state "
            "(repo TEXT NOT NULL, ticket_id TEXT NOT NULL, workflow_state TEXT, "
            "PRIMARY KEY (repo, ticket_id))"
        )
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, ?, 'merged')",
            (REPO, rows(queue.path)["12"]["ticket_id"]),
        )
    for _ in range(5):
        poll(feeder, clock)

    assert github.filed[(REPO, 12)]["state"] == "open"
    assert f"issue-record:{REPO}#12" in github.calls
    assert parent(github)["state"] == "closed"


def test_parts_merged_before_the_upgrade_are_never_read(tmp_path: Path) -> None:
    clock = [START]
    github = FakeGitHub()
    github.clock = lambda: clock[0]
    github.filed[(REPO, PARENT)] = {
        "title": "Parent", "body": "x\n", "state": "open", "labels": ("factory:ready",),
    }
    github.filed[(REPO, 11)] = {
        "title": "Part", "body": auto_part(1), "state": "open", "labels": (),
    }
    _, queue, _, _ = make_feeder(tmp_path, github=github, now=clock)
    merge_in_orch(queue, 11)
    with queue.connect() as connection:
        connection.execute("ALTER TABLE feeder_items DROP COLUMN split_noted")

    feeder, _, github, _ = make_feeder(tmp_path, github=github, now=clock)
    feeder.feed_once()
    poll(feeder, clock)

    assert not any(call.startswith("issue-record:") for call in github.calls)
    assert parent(github)["state"] == "open"


def test_a_failed_first_read_does_not_swallow_a_later_merge(tmp_path: Path) -> None:
    feeder, queue, github, clock = fresh_board_with_an_old_part_and_an_open_follow_up(tmp_path)
    github.fail["closed_issues"] = 2

    poll(feeder, clock)
    merge_in_orch(queue, 12)
    for _ in range(5):
        poll(feeder, clock)

    assert parent(github)["state"] == "closed"


def test_a_ticket_state_without_workflow_state_reads_no_merges(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})
    with queue.connect() as connection:
        connection.execute("CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, stuck INTEGER)")
    lines: list[str] = []
    feeder.log = lines.append

    close(github, clock, 11)
    close(github, clock, 12)
    poll(feeder, clock)

    assert parent(github)["state"] == "closed"
    assert not [line for line in lines if "split" in line and "cannot" in line]


def test_a_linear_project_reads_no_closed_issues(tmp_path: Path) -> None:
    from tests.test_feeder import LINEAR_FACTORY_MD, LINEAR_ORCH

    feeder, _, github, _ = make_feeder(tmp_path, orch=LINEAR_ORCH, factory_text=LINEAR_FACTORY_MD)
    feeder.feed_once()
    feeder.feed_once()

    assert not any(call.startswith("closed-since:") for call in github.calls)


def test_due_split_parent_rechecks_cap_per_cycle_and_rotate_oldest_first(tmp_path: Path) -> None:
    from lib.feeder import SPLIT_RECHECK_MAX_PER_CYCLE, SPLIT_UNSETTLED_TABLE

    feeder, queue, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})
    parents = list(range(100, 100 + SPLIT_RECHECK_MAX_PER_CYCLE + 3))
    with queue.connect() as connection:
        connection.executemany(
            f"INSERT INTO {SPLIT_UNSETTLED_TABLE} (repo, parent, checked_at) VALUES (?, ?, ?)",
            [(REPO.lower(), p, 100.0 + i) for i, p in enumerate(parents)],
        )
    for p in parents:
        github.filed[(REPO, p)] = {"title": f"Parent {p}", "body": "", "state": "open", "labels": ()}
    github.calls.clear()
    clock[0] += 1_000.0
    feeder.feed_once()
    first_batch = [
        int(call.rsplit("#", 1)[1]) for call in github.calls if call.startswith("split-children:")
    ]
    assert first_batch == parents[:SPLIT_RECHECK_MAX_PER_CYCLE]

    github.calls.clear()
    clock[0] += 10.0
    feeder.feed_once()
    second_batch = [
        int(call.rsplit("#", 1)[1]) for call in github.calls if call.startswith("split-children:")
    ]
    assert second_batch == parents[SPLIT_RECHECK_MAX_PER_CYCLE:]


def test_split_parent_recheck_breaks_on_quota_deferred_and_preserves_remaining(tmp_path: Path) -> None:
    from lib.feeder import SPLIT_UNSETTLED_TABLE
    from lib.poll_source import QuotaDeferred

    feeder, queue, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})
    parents = [201, 202, 203]
    with queue.connect() as connection:
        connection.executemany(
            f"INSERT INTO {SPLIT_UNSETTLED_TABLE} (repo, parent, checked_at) VALUES (?, ?, ?)",
            [(REPO.lower(), p, 100.0 + i) for i, p in enumerate(parents)],
        )
    for p in parents:
        github.filed[(REPO, p)] = {"title": f"Parent {p}", "body": "", "state": "open", "labels": ()}
    attempted: list[int] = []

    def defer(repo: str, parent_num: int):
        attempted.append(parent_num)
        raise QuotaDeferred("secondary limit")

    github.split_children = defer
    clock[0] += 1_000.0
    feeder.feed_once()
    assert attempted == [201]
    with queue.connect() as connection:
        kept = dict(connection.execute(
            f"SELECT parent, checked_at FROM {SPLIT_UNSETTLED_TABLE} WHERE repo = ?", (REPO.lower(),)
        ).fetchall())
    assert kept == {201: 100.0, 202: 101.0, 203: 102.0}


def outside(number: int, **changes: object) -> dict:
    return {"title": f"Part {number}", "body": f"Split from #{PARENT}\n", "state": "open",
            "labels": (), "author": "someone-else", **changes}


def test_an_outside_authors_part_never_closes_the_parent(tmp_path: Path) -> None:
    feeder, _, github, clock = board(tmp_path, {})
    github.filed[(REPO, 11)] = outside(11)
    close(github, clock, 11)
    poll(feeder, clock)

    assert parent(github)["state"] == "open"
    assert parent_comments(github) == []
    assert writes(github) == []


def test_an_outside_authors_open_part_does_not_keep_the_parent_open(tmp_path: Path) -> None:
    feeder, _, github, clock = board(tmp_path, {11: auto_part(1)})
    github.filed[(REPO, 12)] = outside(12)
    close(github, clock, 11)
    poll(feeder, clock)

    assert parent(github)["state"] == "closed"
    [comment] = parent_comments(github)
    assert "#11" in comment and "#12" not in comment


def test_a_recorded_split_child_counts_whoever_filed_it(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, {})
    github.filed[(REPO, 11)] = outside(11)
    with queue.connect() as connection:
        connection.execute(
            "CREATE TABLE split_lineage (repo TEXT, child_issue INTEGER, parent_issue INTEGER, parent_pr INTEGER)"
        )
        connection.execute("INSERT INTO split_lineage VALUES (?, 11, ?, 9)", (REPO, PARENT))
    close(github, clock, 11)
    poll(feeder, clock)

    assert parent(github)["state"] == "closed"


def test_a_split_line_with_an_overlong_number_does_not_stop_the_feed(tmp_path: Path) -> None:
    feeder, _, github, clock = board(tmp_path, {11: auto_part(1)})
    github.filed[(REPO, 12)] = outside(12, body=f"Split from #{'9' * 5_000}\n")
    close(github, clock, 11)
    close(github, clock, 12)
    poll(feeder, clock)

    assert parent(github)["state"] == "closed"


def split_from(number: int) -> str:
    return f"Split from #{number}\n\n## Acceptance criteria\n\n- ac-1: z.\n"


def file_part(github: FakeGitHub, number: int, source: int, **changes: object) -> None:
    github.filed[(REPO, number)] = {
        "title": f"Part {number}", "body": split_from(source), "state": "open", "labels": (), **changes,
    }


def stuck_on_a_replaced_part(tmp_path: Path, **replacement: object):
    feeder, queue, github, clock = board(tmp_path, {11: auto_part(1), 12: auto_part(2)})
    close(github, clock, 12, reason="not_planned")
    file_part(github, 20, 12, **replacement)
    close(github, clock, 11)
    poll(feeder, clock)
    assert parent(github)["state"] == "open"
    return feeder, queue, github, clock


def recheck(feeder, clock: list[float]) -> None:
    for _ in range(3):
        poll(feeder, clock)


def test_a_completed_replacement_closes_the_stuck_parent_on_a_recheck(tmp_path: Path) -> None:
    feeder, queue, github, clock = stuck_on_a_replaced_part(tmp_path)
    recheck(feeder, clock)
    assert parent(github)["state"] == "open"

    close(github, clock, 20)
    recheck(feeder, clock)

    with queue.connect() as connection:
        assert not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'split_lineage'"
        ).fetchone()
    assert parent(github)["state"] == "closed"
    assert parent(github)["reason"] == "completed"
    [comment] = parent_comments(github)
    assert "#11, #12 (replaced by #20), #20" in comment


def test_a_parent_already_stuck_closes_without_another_issue_closing(tmp_path: Path) -> None:
    from lib.feeder import SPLIT_UNSETTLED_TABLE

    clock = [START]
    github = FakeGitHub()
    github.clock = lambda: clock[0]
    old = {"state": "closed", "closed_at": START - 86_400}
    file_part(github, PARENT, 1, body="The big ticket.\n")
    file_part(github, 11, PARENT, reason="completed", **old)
    file_part(github, 12, PARENT, reason="not_planned", **old)
    file_part(github, 20, 12, reason="completed", **old)
    feeder, queue, github, _ = make_feeder(tmp_path, github=github, now=clock)
    with queue.connect() as connection:
        connection.execute(
            f"INSERT INTO {SPLIT_UNSETTLED_TABLE} (repo, parent, checked_at) VALUES (?, ?, ?)",
            (REPO, PARENT, START - 3_600),
        )

    feeder.feed_once()

    assert parent(github)["state"] == "closed"


def test_every_descendant_of_a_replacement_must_complete(tmp_path: Path) -> None:
    feeder, _, github, clock = stuck_on_a_replaced_part(tmp_path)
    file_part(github, 21, 12)
    file_part(github, 30, 20)
    file_part(github, 31, 21)
    close(github, clock, 20, reason="not_planned")
    close(github, clock, 21)
    close(github, clock, 30)
    recheck(feeder, clock)
    assert parent(github)["state"] == "open"

    close(github, clock, 31)
    recheck(feeder, clock)

    assert parent(github)["state"] == "closed"


def test_a_replacement_merged_in_orch_counts_as_done(tmp_path: Path) -> None:
    feeder, queue, github, clock = stuck_on_a_replaced_part(tmp_path)

    merge_in_orch(queue, 20)
    recheck(feeder, clock)

    assert github.filed[(REPO, 20)]["state"] == "open"
    assert parent(github)["state"] == "closed"


def test_a_parent_whose_only_part_was_replaced_closes(tmp_path: Path) -> None:
    feeder, _, github, clock = board(tmp_path, {12: auto_part(2)})
    close(github, clock, 12, reason="not_planned")
    file_part(github, 20, 12)
    poll(feeder, clock)
    assert parent(github)["state"] == "open"

    close(github, clock, 20)
    recheck(feeder, clock)

    assert parent(github)["state"] == "closed"


@pytest.mark.parametrize("reason", ["not_planned", "duplicate", None])
def test_an_abandoned_replacement_keeps_the_parent_open(tmp_path: Path, reason: str | None) -> None:
    feeder, _, github, clock = stuck_on_a_replaced_part(tmp_path)

    close(github, clock, 20, reason=reason)
    recheck(feeder, clock)

    assert parent(github)["state"] == "open"
    assert writes(github) == []


def test_an_abandoned_replacement_beside_a_completed_one_keeps_the_parent_open(tmp_path: Path) -> None:
    feeder, _, github, clock = stuck_on_a_replaced_part(tmp_path)
    file_part(github, 21, 12)

    close(github, clock, 20)
    close(github, clock, 21, reason="not_planned")
    recheck(feeder, clock)

    assert parent(github)["state"] == "open"


def test_an_untrusted_replacement_neither_closes_nor_holds_the_parent(tmp_path: Path) -> None:
    feeder, _, github, clock = stuck_on_a_replaced_part(tmp_path, author="someone-else")
    close(github, clock, 20)
    recheck(feeder, clock)
    assert parent(github)["state"] == "open"
    assert writes(github) == []

    file_part(github, 21, 12)
    file_part(github, 22, 12, author="someone-else")
    close(github, clock, 21)
    recheck(feeder, clock)

    assert parent(github)["state"] == "closed"
    [comment] = parent_comments(github)
    assert "#21" in comment and "#20" not in comment and "#22" not in comment


@pytest.mark.parametrize(("reason", "state"), [("completed", "closed"), ("not_planned", "open")])
def test_a_split_link_back_to_the_parent_does_not_count_as_a_part(
    tmp_path: Path, reason: str, state: str
) -> None:
    feeder, _, github, clock = stuck_on_a_replaced_part(tmp_path)
    parent(github)["body"] = split_from(20)

    close(github, clock, 20, reason=reason)
    recheck(feeder, clock)

    assert parent(github)["state"] == state


def test_a_cycle_below_the_parent_ends_and_keeps_it_open(tmp_path: Path) -> None:
    feeder, _, github, clock = stuck_on_a_replaced_part(tmp_path)
    file_part(github, 21, 20)
    close(github, clock, 20, reason="not_planned")
    close(github, clock, 21, reason="not_planned")
    fresh, reads = github.split_children, []

    def cyclic(repo: str, number: int):
        reads.append(number)
        if len(reads) >= 50:
            raise RuntimeError("the walk does not end")
        return (github.issue_record(repo, 20),) if number == 21 else fresh(repo, number)

    github.split_children = cyclic
    recheck(feeder, clock)

    assert 21 in reads and len(reads) < 50
    assert parent(github)["state"] == "open"
    assert writes(github) == []


def propose_split(queue, number: int, outcome: str, state: str) -> None:
    """Issue number is on PR number + 490, whose plan proposed a split."""
    merge_in_orch(queue, number)
    with queue.connect() as connection:
        connection.execute("CREATE TABLE plan_events (repo TEXT, ticket_id TEXT, comment_id TEXT, outcome TEXT)")
        connection.execute("INSERT INTO plan_events VALUES (?, ?, '77', ?)", (REPO, str(number + 490), outcome))
    move(queue, number, state)


def move(queue, number: int, state: str) -> None:
    with queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET workflow_state = ? WHERE ticket_id = ?", (state, str(number + 490))
        )


@pytest.mark.parametrize("ended", ["merged", "abandoned"])
@pytest.mark.parametrize(
    ("outcome", "state"),
    [("waiting-max-size", "waiting-max"), ("waiting-max-size", "building"), ("auto-split", "plan-check")],
)
def test_a_part_filed_by_hand_leaves_the_parent_open_while_its_split_is_undecided(
    tmp_path: Path, outcome: str, state: str, ended: str
) -> None:
    feeder, queue, github, clock = board(tmp_path, {11: split_from(PARENT)})
    propose_split(queue, PARENT, outcome, state)

    close(github, clock, 11)
    recheck(feeder, clock)
    assert parent(github)["state"] == "open"
    assert writes(github) == []

    move(queue, PARENT, ended)
    recheck(feeder, clock)
    assert parent(github)["state"] == "closed"


@pytest.mark.parametrize(
    ("pr", "source", "state"),
    [("500", f"#{PARENT}", "open"), (str(PARENT), None, "open"), ("500", f"#{PARENT}0", "closed")],
    ids=["its-source-issue", "names-no-source-issue", "another-source-issue"],
)
def test_a_capped_pr_the_feeder_never_fed_keeps_only_its_own_parent_open(
    tmp_path: Path, pr: str, source: str | None, state: str
) -> None:
    feeder, queue, github, clock = board(tmp_path, {11: split_from(PARENT)})
    with queue.connect() as connection:
        connection.executescript(
            "CREATE TABLE ticket_state (repo TEXT, ticket_id TEXT, workflow_state TEXT);"
            "CREATE TABLE plan_events (repo TEXT, ticket_id TEXT, comment_id TEXT, outcome TEXT);"
            "CREATE TABLE ticket_sources (repo TEXT, ticket_id TEXT, source TEXT, pr_number TEXT);"
        )
        connection.execute("INSERT INTO ticket_state VALUES (?, ?, 'waiting-max')", (REPO, pr))
        connection.execute("INSERT INTO plan_events VALUES (?, ?, '77', 'waiting-max-size')", (REPO, pr))
        if source is not None:
            connection.execute("INSERT INTO ticket_sources VALUES (?, ?, ?, ?)", (REPO, pr, source, pr))

    close(github, clock, 11)
    recheck(feeder, clock)
    assert parent(github)["state"] == state

    with queue.connect() as connection:
        connection.execute("UPDATE ticket_state SET workflow_state = 'abandoned'")
    recheck(feeder, clock)
    assert parent(github)["state"] == "closed"


def test_a_live_parent_whose_plan_proposed_no_split_still_closes_with_its_parts(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, {11: split_from(PARENT)})
    propose_split(queue, PARENT, "queued-plan-build", "building")

    close(github, clock, 11)
    poll(feeder, clock)

    assert parent(github)["state"] == "closed"


def test_a_replaced_part_with_an_undecided_split_keeps_the_grandparent_open(tmp_path: Path) -> None:
    feeder, queue, github, clock = stuck_on_a_replaced_part(tmp_path)
    propose_split(queue, 12, "waiting-max-size", "waiting-max")

    close(github, clock, 20)
    recheck(feeder, clock)
    assert parent(github)["state"] == "open"

    move(queue, 12, "abandoned")
    recheck(feeder, clock)
    assert parent(github)["state"] == "closed"


@pytest.mark.parametrize(
    ("reason", "status", "held", "ticket"),
    [
        ("completed", COMPLETED, ("done", 0), "review"),
        ("not_planned", NOT_PLANNED, ("abandoned", 1), "abandoned"),
    ],
)
def test_a_split_parent_closed_as_completed_keeps_its_path(
    tmp_path: Path, reason: str, status, held: tuple[str, int], ticket: str
) -> None:
    feeder, queue, github, clock = board(tmp_path, {11: split_from(PARENT)})
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk,"
            " issue_created_at, branch, pr_number, ticket_id, first_seen_at, seen_at, fed_at,"
            " touches, released) VALUES (?, ?, 'github', 't', 'claude', 'done', 'high', 1,"
            " 'factory/issue-10', '490', '490', 1, 1, 1, '[\"lib/parent.py\"]', 0)",
            (REPO, str(PARENT)),
        )
    github.pulls[(REPO, 490)] = {"head": "factory/issue-10", "base": "main"}
    github.statuses = {ref(490): OPEN_PULL, ref(PARENT): status}
    github.issues[REPO] = [issue(11, body=f"Split from #{PARENT}\n\nTouches: lib/x.py")]
    close(github, clock, PARENT, reason)

    clock[0] += 60
    assert len(feeder.feed_once().fed) == 1
    poll(feeder, clock)

    found = rows(tmp_path / "orch.db")
    assert (found[str(PARENT)]["state"], found[str(PARENT)]["released"]) == held
    assert found["11"]["state"] == "fed"
    assert len(closed_issue_wakes(tmp_path)) == held[1]

    dispatcher = dispatcher_for(tmp_path, queue, feeder=feeder)
    with queue.connect() as connection:
        connection.execute("INSERT OR IGNORE INTO tracked_tickets VALUES (?, '490', 'github', 1)", (REPO,))
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state, gate_count, stuck)"
            " VALUES (?, '490', 'review', 0, 0)", (REPO,),
        )
    for _ in range(2):
        clock[0] += 60
        dispatcher.poll_once(FeederSource(github))

    with queue.connect() as connection:
        assert connection.execute(
            "SELECT workflow_state FROM ticket_state WHERE ticket_id = '490'"
        ).fetchone()[0] == ticket
    assert len(closed_issue_wakes(tmp_path)) == held[1]
