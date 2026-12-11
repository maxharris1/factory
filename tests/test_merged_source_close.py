from __future__ import annotations

from pathlib import Path

from tests.test_feeder import FACTORY_MD, GITHUB_ORCH, FakeGitHub, make_feeder, rows

REPO = "owner/app"
ISSUE = 11
TICKET = "501"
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


def merge(queue, *, base: str | None, stack_parent: str | None = None) -> None:
    with queue.connect() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS ticket_state "
            "(repo TEXT NOT NULL, ticket_id TEXT NOT NULL, workflow_state TEXT, "
            "PRIMARY KEY (repo, ticket_id))"
        )
        connection.execute(
            "INSERT INTO feeder_items (repo, issue, tracker, title, harness, state, risk, "
            "issue_created_at, first_seen_at, seen_at, ticket_id, pr_number, base_branch, "
            "stack_parent_branch) "
            "VALUES (?, ?, 'github', 'Ticket', 'claude', 'done', 'high', 1, 1, 1, ?, ?, ?, ?)",
            (REPO, str(ISSUE), TICKET, TICKET, base, stack_parent),
        )
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, ?, 'merged')",
            (REPO, TICKET),
        )


def poll(feeder, clock: list[float]) -> None:
    clock[0] += 60
    feeder.feed_once()


def writes(github: FakeGitHub) -> list[str]:
    return [call for call in github.calls if call.startswith(("close:", "unlabel:"))]


def issue(github: FakeGitHub) -> dict:
    return github.filed[(REPO, ISSUE)]


def test_a_merge_into_a_non_default_base_closes_the_issue_and_strips_the_label(
    tmp_path: Path,
) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    merge(queue, base="dev")

    poll(feeder, clock)

    assert writes(github) == [f"unlabel:{REPO}#{ISSUE}:factory:ready", f"close:{REPO}#{ISSUE}"]
    assert issue(github)["state"] == "closed"
    assert issue(github)["reason"] == "completed"
    assert "factory:ready" not in issue(github)["labels"]
    assert rows(queue.path)[str(ISSUE)]["source_settled"] == 1


def test_an_issue_github_already_closed_is_not_closed_again(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, state="closed")
    merge(queue, base="main")

    poll(feeder, clock)
    assert writes(github) == [f"unlabel:{REPO}#{ISSUE}:factory:ready"]

    github.calls.clear()
    poll(feeder, clock)
    assert writes(github) == []


def test_an_issue_without_the_label_still_closes(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path)
    issue(github)["labels"] = ()
    merge(queue, base="main")

    poll(feeder, clock)

    assert issue(github)["state"] == "closed"


def test_a_failed_close_retries_next_poll(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    github.fail["close"] = 1
    merge(queue, base="dev")

    poll(feeder, clock)
    assert issue(github)["state"] == "open"
    assert rows(queue.path)[str(ISSUE)]["source_settled"] == 0

    poll(feeder, clock)
    assert issue(github)["state"] == "closed"
    assert [call for call in github.calls if call.startswith("close:")] == [f"close:{REPO}#{ISSUE}"]

    poll(feeder, clock)
    assert [call for call in github.calls if call.startswith("close:")] == [f"close:{REPO}#{ISSUE}"]


def test_a_failed_unlabel_retries_next_poll(tmp_path: Path) -> None:
    feeder, queue, github, clock = board(tmp_path, dev=True)
    github.fail["unlabel"] = 1
    merge(queue, base="dev")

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
    merge(queue, base="factory/issue-10", stack_parent="factory/issue-10")

    poll(feeder, clock)
    poll(feeder, clock)

    assert writes(github) == []
    assert issue(github)["state"] == "open"
    assert rows(queue.path)[str(ISSUE)]["source_settled"] == 1


def test_a_merge_before_the_upgrade_is_never_closed(tmp_path: Path) -> None:
    _, queue, github, clock = board(tmp_path)
    merge(queue, base="main")
    with queue.connect() as connection:
        connection.execute("ALTER TABLE feeder_items DROP COLUMN source_settled")

    feeder, _, github, _ = make_feeder(tmp_path, github=github, now=clock)
    poll(feeder, clock)

    assert writes(github) == []
    assert issue(github)["state"] == "open"
