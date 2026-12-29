from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib.followups import has_marker, split_limit_marker
from lib.orch_yml import Intake, Project
from tests.test_dispatcher import job_count
from tests.test_plan_size import PLAN_BODY, SPLIT_BODY, FlakyCreates, SplitFlow, estimated, size_wakes

REPO = "owner/repo"
ISSUE = 1117
TRUSTED = "grok-login"
OVER_SIZE = estimated(300, SPLIT_BODY)


class IssueActions(FlakyCreates):
    def __init__(self, issues: dict[int, tuple[str, str]], fail_at: int = 0) -> None:
        super().__init__(fail_at)
        self.source = issues
        self.reads: list[int] = []
        self.read_error: Exception | None = None

    def read_followup_issue(self, repo: str, number: int) -> SimpleNamespace:
        assert repo == REPO
        if self.read_error is not None:
            error, self.read_error = self.read_error, None
            raise error
        self.reads.append(number)
        author, body = self.source.get(number, (TRUSTED, "An original ticket.\n"))
        return SimpleNamespace(author=author, title="", body=body)


class DepthFlow(SplitFlow):
    def __init__(
        self,
        tmp_path: Path,
        limit: int | None,
        *,
        lineage: tuple[tuple[int, int], ...] = (),
        issues: dict[int, tuple[str, str]] | None = None,
        fail_at: int = 0,
    ) -> None:
        super().__init__(tmp_path)
        self.actions = IssueActions(issues or {}, fail_at)
        self.dispatcher.review_actions = self.actions
        self.limit(limit)
        with self.queue.connect() as connection:
            connection.execute(
                "CREATE TABLE split_lineage (repo TEXT NOT NULL, child_issue INTEGER NOT NULL, "
                "parent_issue INTEGER NOT NULL, parent_pr INTEGER NOT NULL, PRIMARY KEY (repo, child_issue))"
            )
            connection.executemany(
                "INSERT INTO split_lineage VALUES (?, ?, ?, ?)",
                [(REPO, child, parent, 9000 + parent) for child, parent in lineage],
            )

    def limit(self, value: int | None) -> None:
        self.factory = replace(self.factory, split_max_depth=value)

    def split(self) -> str:
        return self.plan("500", "ac=met", OVER_SIZE)

    def limit_comments(self) -> list[str]:
        return [text for text in self.actions.pr_comments if has_marker(text, split_limit_marker("500"))]


def assert_split(flow: DepthFlow) -> None:
    assert list(flow.actions.issues) == [300, 301]
    assert flow.limit_comments() == []
    assert flow.state()["workflow_state"] == "abandoned"


def assert_held(flow: DepthFlow, reason: str) -> None:
    assert flow.actions.issues == {}
    assert flow.actions.pulls_closed == []
    assert flow.state()["workflow_state"] == "waiting-max"
    assert job_count(flow.queue, "build") == 0
    [text] = flow.limit_comments()
    assert reason in text
    [wake] = size_wakes(flow)
    assert reason in wake["detail"].splitlines()[0]
    assert "already filed" not in text + wake["detail"]


def legacy(parent: int, author: str = TRUSTED) -> tuple[str, str]:
    return author, f"Split from #{parent}\n\n## Acceptance criteria\n- ac-1: x.\n"


def test_an_unset_limit_splits_at_any_depth_and_reads_no_issue(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, None, lineage=((ISSUE, 20), (20, 10)))

    assert flow.split() == "auto-split"

    assert_split(flow)
    assert flow.actions.reads == []


def test_a_zero_limit_holds_an_original_ticket(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 0)

    assert flow.split() == "waiting-max-size"

    assert_held(flow, "split.max_depth is 0")


def test_a_limit_of_one_splits_an_original_ticket_once(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 1)

    assert flow.split() == "auto-split"

    assert_split(flow)
    with flow.queue.connect() as connection:
        rows = connection.execute("SELECT child_issue, parent_issue FROM split_lineage ORDER BY child_issue").fetchall()
    assert [tuple(row) for row in rows] == [(300, ISSUE), (301, ISSUE)]


@pytest.mark.parametrize(
    ("limit", "lineage", "issues", "held"),
    [
        pytest.param(1, ((ISSUE, 10),), {}, True, id="child-at-1"),
        pytest.param(2, ((ISSUE, 10),), {}, False, id="child-under-2"),
        pytest.param(2, ((ISSUE, 20), (20, 10)), {}, True, id="nested-at-2"),
        pytest.param(3, ((ISSUE, 20), (20, 10)), {}, False, id="nested-under-3"),
        pytest.param(1, (), {ISSUE: legacy(10)}, True, id="legacy-child-at-1"),
        pytest.param(2, (), {ISSUE: legacy(10)}, False, id="legacy-child-under-2"),
        pytest.param(2, ((20, 10),), {ISSUE: legacy(20)}, True, id="legacy-then-lineage"),
        pytest.param(2, ((ISSUE, 20),), {20: legacy(10)}, True, id="lineage-then-legacy"),
        pytest.param(1, ((ISSUE, 10),), {ISSUE: (TRUSTED, "Edited.\n")}, True, id="lineage-beats-edited-body"),
        pytest.param(1, (), {ISSUE: legacy(10, "Grok-Login")}, True, id="login-case"),
        pytest.param(1, (), {ISSUE: legacy(10, "stranger")}, False, id="untrusted-author"),
    ],
)
def test_split_depth_counts_lineage_and_trusted_split_from_edges(
    tmp_path: Path,
    limit: int,
    lineage: tuple[tuple[int, int], ...],
    issues: dict[int, tuple[str, str]],
    held: bool,
) -> None:
    flow = DepthFlow(tmp_path, limit, lineage=lineage, issues=issues)

    assert flow.split() == ("waiting-max-size" if held else "auto-split")

    if held:
        assert_held(flow, f"split.max_depth is {limit}")
    else:
        assert_split(flow)


def test_a_project_intake_trusted_author_counts(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 1, issues={ISSUE: legacy(10, "Operator")})
    flow.dispatcher.wake_routes[REPO] = Project(
        REPO, intake=Intake(label="factory:ready", trusted=frozenset({"operator"}))
    )

    assert flow.split() == "waiting-max-size"

    assert_held(flow, "split.max_depth is 1")


@pytest.mark.parametrize(
    ("lineage", "issues"),
    [
        pytest.param(((ISSUE, ISSUE),), {}, id="lineage-self"),
        pytest.param(((ISSUE, 20), (20, ISSUE)), {}, id="lineage"),
        pytest.param((), {ISSUE: legacy(20), 20: legacy(ISSUE)}, id="split-from"),
        pytest.param(((ISSUE, 20),), {20: legacy(ISSUE)}, id="mixed"),
        pytest.param(((ISSUE, 30), (30, 20), (20, 30)), {}, id="above-the-ticket"),
    ],
)
def test_a_cycle_ends_and_counts_as_over_the_limit(
    tmp_path: Path, lineage: tuple[tuple[int, int], ...], issues: dict[int, tuple[str, str]]
) -> None:
    flow = DepthFlow(tmp_path, 50, lineage=lineage, issues=issues)

    assert flow.split() == "waiting-max-size"

    assert_held(flow, "cycle")


def pending_flow(tmp_path: Path, **kwargs) -> DepthFlow:
    flow = DepthFlow(tmp_path, None, fail_at=1, **kwargs)
    assert flow.split() == "auto-split"
    assert flow.state()["workflow_state"] == "plan-check"
    return flow


@pytest.mark.parametrize(
    ("limit", "lineage", "reason"),
    [(1, ((ISSUE, 10),), "split.max_depth is 1"), (50, ((ISSUE, 20), (20, ISSUE)), "cycle")],
    ids=["depth", "cycle"],
)
def test_a_pending_split_is_rechecked_before_it_files(
    tmp_path: Path, limit: int, lineage: tuple[tuple[int, int], ...], reason: str
) -> None:
    flow = pending_flow(tmp_path, lineage=lineage)
    flow.limit(limit)

    flow.poll()
    flow.poll()

    assert_held(flow, reason)


def test_a_retried_finish_on_a_capped_ticket_comments_once_and_files_nothing(tmp_path: Path) -> None:
    flow = pending_flow(tmp_path, lineage=((ISSUE, 10),))
    flow.limit(1)
    flow.actions.crash_after_post = True
    with pytest.raises(SystemExit):
        flow.poll()
    assert flow.state()["workflow_state"] == "plan-check"
    assert len(flow.limit_comments()) == 1
    flow.actions.crash_after_post = False

    flow.dispatcher.plan.finish_auto_split(flow.snapshot())
    flow.dispatcher.plan.finish_auto_split(flow.snapshot())

    assert_held(flow, "split.max_depth is 1")


def test_a_capped_plan_whose_comment_crashed_is_held_with_one_comment(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 1, lineage=((ISSUE, 10),))
    flow.actions.crash_after_post = True
    with pytest.raises(SystemExit):
        flow.split()
    flow.actions.crash_after_post = False

    flow.poll()

    assert_held(flow, "split.max_depth is 1")


def test_an_allowed_split_interrupted_between_children_still_finishes(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 2, lineage=((ISSUE, 10),), fail_at=2)
    assert flow.split() == "auto-split"
    assert list(flow.actions.issues) == [300]

    flow.poll()

    assert_split(flow)
    assert flow.actions.creates == 2


def test_a_limit_lowered_after_the_first_child_files_no_more_and_names_it(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, None)
    flow.actions.crash_after_create = True
    with pytest.raises(SystemExit):
        flow.split()
    flow.actions.crash_after_create = False
    flow.limit(0)
    flow.actions.crash_after_post = True
    with pytest.raises(SystemExit):
        flow.poll()
    flow.actions.crash_after_post = False

    flow.poll()
    flow.poll()

    assert flow.actions.creates == 1
    assert flow.state()["workflow_state"] == "waiting-max"
    with flow.queue.connect() as connection:
        rows = connection.execute("SELECT child_issue, parent_issue, parent_pr FROM split_lineage").fetchall()
    assert [tuple(row) for row in rows] == [(300, ISSUE, 42)]
    [text] = flow.limit_comments()
    assert "Parts already filed: #300." in text
    [wake] = size_wakes(flow)
    assert "parts already filed: #300" in wake["detail"].splitlines()[0]


def test_an_unreadable_ancestor_files_nothing_until_it_can_be_read(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 1, issues={ISSUE: legacy(10)})
    flow.actions.read_error = RuntimeError("transient read failure")
    with pytest.raises(RuntimeError, match="transient read failure"):
        flow.split()
    assert flow.actions.issues == {}
    assert flow.state()["workflow_state"] == "plan-check"

    flow.poll()

    assert_held(flow, "split.max_depth is 1")


def test_a_capped_ticket_without_a_proposed_split_gets_no_limit_comment(tmp_path: Path) -> None:
    flow = DepthFlow(tmp_path, 1, lineage=((ISSUE, 10),))

    assert flow.plan("500", "ac=met", estimated(300, PLAN_BODY)) == "waiting-max-size"

    assert flow.limit_comments() == []
