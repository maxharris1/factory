from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lib.brief import render_brief
from lib.commands.poll import _runtime as poll_runtime
from lib.dispatch.followups import FollowupReadClient, FollowupWriteClient, Followups
from lib.dispatch.schema import StateSchema
from lib.dispatch.types import Comment, TicketRef, TrackedTicket
from lib.dispatcher import Dispatcher, PollLoop
from lib.eval_report import build_metrics
from lib.factory_md import FactoryConfig, parse_factory_context
from lib.feeder_gates import Ref, github_ref
from lib.followups import (
    AUTO_CLOSE_PREFLIGHT_NOTICE_ID,
    DEFAULT_FOLLOWUP_INTAKE_LABEL,
    FOLLOWUP_AUTO_CLOSE_NOTICE,
    FOLLOWUP_STALE_SECONDS,
    FOLLOWUP_SWEEP_RETRY_BASE_SECONDS,
    FOLLOWUP_SWEEP_RETRY_MAX_SECONDS,
    FOLLOWUP_SWEEP_SECONDS,
    ISSUE_BODY_LIMIT,
    AutoCloseBodyLimitError,
    FollowupCloseOutcome,
    FollowupFilingGroup,
    FollowupIssueComment,
    FollowupIssueSnapshot,
    FollowupSweepResult,
    FollowupSweepSchedule,
    OpenTicketRef,
    auto_close_body_marker,
    auto_close_body_notice_ids,
    auto_close_comment,
    auto_close_marker,
    can_fit_auto_close_body_marker,
    evaluate_followup_eligibility,
    evaluate_followup_issue_guards,
    followup_addition,
    followup_issue,
    has_auto_close_body_marker,
    has_followup_provenance,
    is_auto_close_comment,
    is_followup_title,
    is_machine_followup_comment,
    split_record,
    sweep_retry_backoff_seconds,
    with_auto_close_body_marker,
)
from lib.github_actions import GH, GhResult, GitHubAdapterError, GitHubReviewActions
from lib.orch_yml import Intake, Project, load_orch_yml
from lib.poll_source import HTTPResult, LivePollSource, PollSourceError
from lib.queue import SQLiteJobQueue
from lib.write_gate import no_scope
from tests import regenerate_brief_snapshots as snapshots

ROOT = Path(__file__).resolve().parents[1]

PERMITTED_CATEGORIES = ("concrete non-blocking runtime, security, data-loss or correctness bug worth scheduling",)
OMISSION_PHRASE = (
    "Never use it for test-coverage or mutation-test gaps, minor refactors, or style, "
    "naming, docstring or cosmetic nits: keep those as `[minor]` in this verdict, or omit them."
)
FORBIDDEN_CATCHALLS = (
    "Mark every other finding",
    "everything else goes in a follow-up",
    "is `[follow-up]` unless",
    "tag it `[follow-up]`.",
    "is also `[follow-up]`.",
    "tag it `[minor]`, or `[follow-up]`.",
)

USER_IMPACT_CRITERIA = (
    "an unmet acceptance criterion",
    "a failed gate (a test, check or build that fails on this head)",
    "a bug a user or the factory would hit in normal operation on a path this PR changed",
    "a shipped doc this PR made wrong",
)
BASE_PROBLEM_RULE = "A problem the base already has does not block unless the PR copies it or newly reaches it."
FOLLOWUPS_APPROVE = "A verdict whose only findings are `[follow-up]` or `[minor]` is `APPROVE` with `ac=met`;"
NEW_FAILURE_BLOCKS = "A real new failure still blocks at any round."
VARIANT_RULE = "a rule an earlier round already raised"


def _factory_md(block_on: str, followup_from: int | None = None) -> str:
    lines = ["review:", f"  block_on: {block_on}"]
    if followup_from is not None:
        lines.append(f"  followup_from_round: {followup_from}")
    return snapshots.FACTORY_MD.replace("review:\n", "\n".join(lines) + "\n", 1)


def _render_review(
    case: str,
    *,
    block_on: str,
    followup_from: int | None = None,
    round_text: str | None = None,
) -> str:
    action, recipient, attempt, head, extra = snapshots.CASES[case]
    detail = dict(extra)
    if round_text is not None:
        detail["round"] = round_text
    job = snapshots._job(action, recipient, attempt, head, detail)
    context, findings = parse_factory_context(_factory_md(block_on, followup_from))
    assert context is not None, findings
    return render_brief(
        job,
        bot=f"{recipient}-bot",
        context=context,
        context_ref="dev",
        factory_root=snapshots.BOX_FACTORY_ROOT,
    )


FILING_ENABLED_CASES = [
    pytest.param("review-user-impact", "user-impact", None, "1/3", "full", id="user-impact-r1-full"),
    pytest.param("review-user-impact-round-2", "user-impact", None, "2/3", "fix-check", id="user-impact-r2-fix-check"),
    pytest.param("review-rebased", "user-impact", None, "2/3", "fix-check", id="user-impact-r2-force-pushed-fix-check"),
    pytest.param("review-update", "user-impact", None, "1/3", "update-check", id="user-impact-r1-update-check"),
    pytest.param("review-update", "user-impact", None, "2/3", "update-check", id="user-impact-r2-update-check"),
    pytest.param("review-user-impact-round-2", "user-impact", 4, "4/5", "fix-check", id="user-impact-f4-r4-fix-check"),
    pytest.param("review-update", "user-impact", 4, "4/5", "update-check", id="user-impact-f4-r4-update-check"),
    pytest.param("review-followups", "any-failure", 2, "3/3", "full", id="any-failure-f2-r3-full"),
    pytest.param("review-round-2-evidence", "any-failure", 2, "2/3", "fix-check", id="any-failure-f2-r2-fix-check"),
    pytest.param("review-update", "any-failure", 2, "2/3", "update-check", id="any-failure-f2-r2-update-check"),
]


@pytest.mark.parametrize(("case", "block_on", "followup_from", "round_text", "expected_mode"), FILING_ENABLED_CASES)
def test_filing_enabled_review_brief_narrows_followup_scope_without_catchalls(
    case: str,
    block_on: str,
    followup_from: int | None,
    round_text: str,
    expected_mode: str,
) -> None:
    brief = _render_review(case, block_on=block_on, followup_from=followup_from, round_text=round_text)
    assert f"Mode: `{expected_mode}`." in brief
    for category in PERMITTED_CATEGORIES:
        assert category in brief
    assert OMISSION_PHRASE in brief
    for forbidden in FORBIDDEN_CATCHALLS:
        assert forbidden not in brief


@pytest.mark.parametrize(
    ("case", "followup_from", "round_text"),
    [
        pytest.param("review-user-impact", None, "1/3", id="user-impact-r1"),
        pytest.param("review-user-impact-round-2", None, "2/3", id="user-impact-r2"),
        pytest.param("review-rebased", None, "2/3", id="user-impact-r2-force-pushed"),
        pytest.param("review-update", None, "1/3", id="user-impact-r1-update"),
        pytest.param("review-user-impact-round-2", 4, "4/5", id="user-impact-f4-r4-fix"),
        pytest.param("review-update", 4, "4/5", id="user-impact-f4-r4-update"),
    ],
)
def test_user_impact_brief_preserves_blocking_bar_and_offers_minor(
    case: str,
    followup_from: int | None,
    round_text: str,
) -> None:
    brief = _render_review(case, block_on="user-impact", followup_from=followup_from, round_text=round_text)
    for criterion in USER_IMPACT_CRITERIA:
        assert criterion in brief
    assert BASE_PROBLEM_RULE in brief
    assert FOLLOWUPS_APPROVE in brief
    assert "`[minor]`" in brief


@pytest.mark.parametrize(
    ("case", "round_text"),
    [
        pytest.param("review-followups", "3/3", id="any-failure-f2-r3-full"),
        pytest.param("review-round-2-evidence", "2/3", id="any-failure-f2-r2-fix-check"),
        pytest.param("review-update", "2/3", id="any-failure-f2-r2-update-check"),
    ],
)
def test_any_failure_followup_brief_preserves_blocking_and_round_policy(case: str, round_text: str) -> None:
    brief = _render_review(case, block_on="any-failure", followup_from=2, round_text=round_text)
    assert NEW_FAILURE_BLOCKS in brief
    assert VARIANT_RULE in brief
    assert FOLLOWUPS_APPROVE in brief


@pytest.mark.parametrize(
    ("case", "followup_from", "round_text"),
    [
        pytest.param("review", None, "1/3", id="any-failure-no-followup-r1"),
        pytest.param("review-round-2-evidence", None, "2/3", id="any-failure-no-followup-r2-fix"),
        pytest.param("review-update", None, "1/3", id="any-failure-no-followup-r1-update"),
        pytest.param("review", 4, "1/5", id="any-failure-before-followup-r1"),
        pytest.param("review-round-3", 4, "3/5", id="any-failure-before-followup-r3"),
    ],
)
def test_non_filing_review_brief_omits_followup_scope_and_tag(
    case: str,
    followup_from: int | None,
    round_text: str,
) -> None:
    brief = _render_review(case, block_on="any-failure", followup_from=followup_from, round_text=round_text)
    assert "[follow-up]" not in brief
    for category in PERMITTED_CATEGORIES:
        assert category not in brief
    assert OMISSION_PHRASE not in brief


NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp()
STALE_AT = NOW - FOLLOWUP_STALE_SECONDS
REPO = "owner/repo"
OTHER_REPO = "owner/other"
SAMPLE_FINDING = "1. [follow-up] lib/a.py:10 misses the boundary check."


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _followup_payload(
    *,
    repo: str = REPO,
    pr: int = 42,
    round_number: int = 4,
    comment_id: str = "1001",
    finding: str = SAMPLE_FINDING,
) -> tuple[str, str, str]:
    url = f"https://github.com/{repo}/pull/{pr}#issuecomment-{comment_id}"
    title, body = followup_issue(repo, pr, round_number, url, comment_id, (finding,), "low")
    addition = followup_addition(repo, pr, round_number, url, comment_id, (finding,))
    return title, body, addition


class _StubPort:
    def __init__(self, projects: Sequence[Project] = ()) -> None:
        self.write_scope = no_scope
        self.trusted_logins: dict[str, dict[str, frozenset[str]]] = {"github": {}}
        self.wake_routes = {project.repo.lower(): project for project in projects}

    def _review_actions(self, ticket: object) -> object:
        raise AssertionError("read-only selection must not access write review actions")

    def record_poll_exception(
        self, repo: str, ticket_id: str, exc: BaseException, *, prefix: str = ""
    ) -> None:
        raise AssertionError("read-only selection must not record poll exceptions")

    def wake_grok_once(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("read-only selection must not send wakes")


class _FakeReader:
    def __init__(
        self,
        *,
        issues: dict[tuple[str, int], FollowupIssueSnapshot | BaseException] | None = None,
        comments: dict[tuple[str, int], Sequence[FollowupIssueComment] | BaseException] | None = None,
        open_tickets: dict[str, Sequence[OpenTicketRef] | BaseException] | None = None,
    ) -> None:
        self.issues = {(repo.lower(), num): value for (repo, num), value in (issues or {}).items()}
        self.comments = {(repo.lower(), num): value for (repo, num), value in (comments or {}).items()}
        self.open_tickets = (
            None
            if open_tickets is None
            else {repo.lower(): value for repo, value in open_tickets.items()}
        )
        self.comment_reads: list[tuple[str, int]] = []
        self.open_ticket_reads: list[str] = []

    def read_followup_issue(self, repo: str, number: int) -> FollowupIssueSnapshot:
        value = self.issues[(repo.lower(), number)]
        if isinstance(value, BaseException):
            raise value
        return value

    def list_followup_comments(self, repo: str, number: int) -> tuple[FollowupIssueComment, ...]:
        self.comment_reads.append((repo.lower(), number))
        value = self.comments.get((repo.lower(), number), ())
        if isinstance(value, BaseException):
            raise value
        return tuple(value)

    def list_open_tickets(self, repo: str) -> tuple[OpenTicketRef, ...]:
        key = repo.lower()
        self.open_ticket_reads.append(key)
        if self.open_tickets is None:
            return tuple(
                OpenTicketRef(github_ref(item.repo, item.number), item.body)
                for item in self.issues.values()
                if isinstance(item, FollowupIssueSnapshot)
                and item.state.lower() == "open"
                and item.repo.lower() == key
            )
        value = self.open_tickets.get(key, ())
        if isinstance(value, BaseException):
            raise value
        return tuple(value)


class _ScriptedGh:
    def __init__(self) -> None:
        self.routes: dict[tuple[str, ...], GhResult | BaseException] = {}
        self.calls: list[tuple[str, ...]] = []

    def route(self, key: tuple[str, ...], response: GhResult | BaseException) -> None:
        self.routes[key] = response

    def __call__(self, argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        items = list(argv)
        assert items[: len(GH)] == list(GH)
        rest = items[len(GH) :]
        assert rest[0] == "api"
        key = tuple(rest[1:])
        self.calls.append(key)
        response = self.routes[key]
        if isinstance(response, BaseException):
            raise response
        return response


def _make_followups(
    tmp_path: Path,
    *,
    now: float = NOW,
    projects: Sequence[Project] = (),
) -> tuple[Followups, Path]:
    db_path = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db_path, clock=lambda: now)

    def connect() -> sqlite3.Connection:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        return conn

    StateSchema(state_path=db_path, connect=connect).initialize()
    return Followups(queue=queue, connect=connect, port=_StubPort(projects)), db_path


def _insert_filing(
    db_path: Path,
    *,
    repo: str = REPO,
    ticket_id: str = "42",
    comment_id: str = "1001",
    round_number: int = 4,
    title: str | None = None,
    body: str | None = None,
    status: str = "commented",
    issue_number: int | None = 300,
    created_at: float = STALE_AT,
    addition: str | None = None,
) -> tuple[str, str]:
    default_title, default_body, _default_add = _followup_payload(
        repo=repo, pr=int(ticket_id), round_number=round_number, comment_id=comment_id
    )
    resolved_title = default_title if title is None else title
    resolved_body = default_body if body is None else body
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO followup_filings (
                repo, ticket_id, comment_id, round, title, body, labels,
                status, issue_number, created_at, addition
            ) VALUES (?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?)
            """,
            (
                repo.lower(),
                ticket_id,
                comment_id,
                round_number,
                resolved_title,
                resolved_body,
                status,
                issue_number,
                created_at,
                addition,
            ),
        )
        conn.commit()
    return resolved_title, resolved_body


def _snapshot(
    *,
    repo: str = REPO,
    number: int = 300,
    state: str = "open",
    is_pull_request: bool = False,
    title: str | None = None,
    body: str | None = None,
    labels: tuple[str, ...] = (),
    created_at: float = STALE_AT,
    author: str | None = "factory-bot",
    author_type: str | None = "User",
    comment_count: int | None = None,
    closed_by: str | None = None,
    closed_by_type: str | None = None,
) -> FollowupIssueSnapshot:
    default_title, default_body, _ = _followup_payload(repo=repo)
    return FollowupIssueSnapshot(
        repo=repo,
        number=number,
        state=state,
        is_pull_request=is_pull_request,
        title=default_title if title is None else title,
        body=default_body if body is None else body,
        labels=labels,
        created_at=created_at,
        author=author,
        author_type=author_type,
        comment_count=comment_count,
        closed_by=closed_by,
        closed_by_type=closed_by_type,
    )


def _issue_json(
    *,
    repo: str = REPO,
    number: int = 300,
    state: str = "open",
    title: str,
    body: str | None,
    labels: Sequence[str] = (),
    created_at: float = STALE_AT,
    author: str | None = "factory-bot",
    author_type: str | None = "User",
    is_pr: bool = False,
    comments: int = 0,
    closed_by: str | None = None,
    closed_by_type: str | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "number": number,
        "state": state,
        "title": title,
        "body": body,
        "labels": [{"name": name} for name in labels],
        "created_at": _iso(created_at),
        "repository_url": f"https://api.github.com/repos/{repo}",
        "user": None if author is None else {"login": author, "type": author_type},
        "comments": comments,
        "closed_by": None if closed_by is None else {"login": closed_by, "type": closed_by_type},
    }
    if is_pr:
        payload["pull_request"] = {"url": f"https://api.github.com/repos/{repo}/pulls/{number}"}
    return payload


def test_inclusive_14_day_boundary_uses_github_created_at(tmp_path: Path) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title_exact, body_exact = _insert_filing(
        db_path, ticket_id="42", comment_id="1001", issue_number=300, created_at=STALE_AT
    )
    title_young, body_young = _insert_filing(
        db_path, ticket_id="43", comment_id="1002", issue_number=301, created_at=NOW - 30 * 86400
    )
    reader = _FakeReader(
        issues={
            (REPO, 300): _snapshot(number=300, title=title_exact, body=body_exact, created_at=STALE_AT),
            (REPO, 301): _snapshot(number=301, title=title_young, body=body_young, created_at=STALE_AT + 1),
        }
    )

    selection = followups.select_eligible_followups(reader, now=NOW)

    assert selection.complete is True
    assert [(d.group.issue_number, d.reason) for d in selection.eligible] == [(300, "eligible")]
    assert [(d.group.issue_number, d.reason) for d in selection.preserved] == [(301, "too-young")]
    assert (REPO, 301) not in reader.comment_reads


def test_unfinished_filings_are_deferred_and_never_eligible(tmp_path: Path) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    _insert_filing(db_path, ticket_id="10", comment_id="101", status="pending", issue_number=None)
    _insert_filing(db_path, ticket_id="11", comment_id="102", status="filed", issue_number=311)
    _insert_filing(db_path, ticket_id="12", comment_id="103", status="commented", issue_number=312)
    _insert_filing(db_path, ticket_id="12", comment_id="104", status="filed", issue_number=312)
    _insert_filing(db_path, ticket_id="13", comment_id="105", status="commented", issue_number=313)
    _insert_filing(db_path, ticket_id="13", comment_id="106", status="pending", issue_number=None)
    title_ok, body_ok = _insert_filing(
        db_path, ticket_id="14", comment_id="107", status="commented", issue_number=314
    )
    reader = _FakeReader(
        issues={(REPO, 314): _snapshot(number=314, title=title_ok, body=body_ok)}
    )

    selection = followups.select_eligible_followups(reader, now=NOW)

    assert [d.group.issue_number for d in selection.eligible] == [314]
    assert selection.preserved == ()
    assert {(d.issue_number, d.reason) for d in selection.deferred} == {
        (None, "unfinished-filing"),
        (311, "unfinished-filing"),
        (312, "unfinished-filing"),
        (313, "unfinished-filing"),
    }


def test_prs_closed_issues_lookalikes_and_unrecorded_issues_are_excluded(tmp_path: Path) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title_pr, body_pr = _insert_filing(db_path, ticket_id="20", comment_id="201", issue_number=320)
    title_closed, body_closed = _insert_filing(db_path, ticket_id="21", comment_id="202", issue_number=321)
    _title_bad, body_bad = _insert_filing(db_path, ticket_id="22", comment_id="203", issue_number=322)
    title_renamed, body_renamed = _insert_filing(db_path, ticket_id="23", comment_id="204", issue_number=323)
    title_no_marker, _ = _insert_filing(db_path, ticket_id="24", comment_id="205", issue_number=324)
    title_moved, body_moved = _insert_filing(db_path, ticket_id="25", comment_id="206", issue_number=325)

    reader = _FakeReader(
        issues={
            (REPO, 320): _snapshot(number=320, title=title_pr, body=body_pr, is_pull_request=True),
            (REPO, 321): _snapshot(number=321, title=title_closed, body=body_closed, state="closed"),
            (REPO, 322): _snapshot(number=322, title="Manual follow-up note", body=body_bad),
            (REPO, 323): _snapshot(number=323, title="Follow-ups from #999 r4", body=body_renamed),
            (REPO, 324): _snapshot(number=324, title=title_no_marker, body="No marker here"),
            (REPO, 325): _snapshot(repo=OTHER_REPO, number=325, title=title_moved, body=body_moved),
            (REPO, 999): _snapshot(number=999, title=title_renamed, body=body_renamed),
        }
    )

    selection = followups.select_eligible_followups(reader, now=NOW)

    assert selection.eligible == ()
    assert selection.deferred == ()
    assert {d.group.issue_number: d.reason for d in selection.preserved} == {
        320: "pull-request",
        321: "closed",
        322: "title-mismatch",
        323: "title-mismatch",
        324: "provenance-mismatch",
        325: "provenance-mismatch",
    }
    assert reader.comment_reads == []
    assert is_followup_title("Follow-ups from #42 r4") is True
    assert is_followup_title("Follow-ups from #0 r4") is False
    assert is_followup_title("Follow-ups from #42 r0") is False


@pytest.mark.parametrize(
    ("labels", "expected_reason"),
    [
        ((DEFAULT_FOLLOWUP_INTAKE_LABEL,), "promotion-label"),
        (("Factory:Ready",), "promotion-label"),
        (("queue:ready",), "promotion-label"),
        (("urgent",), "urgent-label"),
        (("Priority:Urgent",), "urgent-label"),
    ],
)
def test_current_promotion_and_urgency_labels_preserve_followups(
    tmp_path: Path, labels: tuple[str, ...], expected_reason: str
) -> None:
    project = Project(repo=REPO, intake=Intake(label="queue:ready"))
    followups, db_path = _make_followups(tmp_path, now=NOW, projects=(project,))
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    reader = _FakeReader(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body, labels=labels)}
    )

    selection = followups.select_eligible_followups(reader, now=NOW)

    assert selection.eligible == ()
    assert [(d.group.issue_number, d.reason) for d in selection.preserved] == [(300, expected_reason)]
    assert reader.comment_reads == []


def test_bot_and_attributable_addition_comments_remain_eligible_while_human_comments_preserve(
    tmp_path: Path,
) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title_1, body_1, _ = _followup_payload(pr=42, round_number=4, comment_id="1001")
    _, _, addition_2 = _followup_payload(pr=42, round_number=5, comment_id="1002")
    _insert_filing(
        db_path,
        ticket_id="42",
        comment_id="1001",
        round_number=4,
        title=title_1,
        body=body_1,
        issue_number=300,
        addition=None,
    )
    _insert_filing(
        db_path,
        ticket_id="42",
        comment_id="1002",
        round_number=5,
        title="Follow-ups from #42 r5",
        body=body_1,
        issue_number=300,
        addition=addition_2,
    )
    _insert_filing(
        db_path,
        ticket_id="42",
        comment_id="1003",
        round_number=6,
        title="Follow-ups from #42 r6",
        body=body_1,
        issue_number=300,
        addition=None,
    )
    _, _, legacy_addition_3 = _followup_payload(pr=42, round_number=6, comment_id="1003")

    issue = _snapshot(number=300, title=title_1, body=body_1, author="shared-ops", author_type="User")
    machine_comments = (
        FollowupIssueComment("1", "github-actions[bot]", "Bot", "Automated note", STALE_AT + 10),
        FollowupIssueComment("2", "dependabot[bot]", None, "Dependency scan", STALE_AT + 20),
        FollowupIssueComment("3", "shared-ops", "User", addition_2.replace("\n", "\r\n"), STALE_AT + 30),
        FollowupIssueComment("4", "shared-ops", "User", legacy_addition_3, STALE_AT + 40),
    )

    eligible_sel = followups.select_eligible_followups(
        _FakeReader(issues={(REPO, 300): issue}, comments={(REPO, 300): machine_comments}),
        now=NOW,
    )
    assert [(d.group.issue_number, d.reason) for d in eligible_sel.eligible] == [(300, "eligible")]

    for extra_comment in (
        FollowupIssueComment("5", "shared-ops", "User", "Let's keep this open for Q2.", STALE_AT + 50),
        FollowupIssueComment("6", "teammate", "User", addition_2, STALE_AT + 50),
        FollowupIssueComment("7", None, None, "Comment from deleted user", STALE_AT + 50),
    ):
        preserved_sel = followups.select_eligible_followups(
            _FakeReader(
                issues={(REPO, 300): issue},
                comments={(REPO, 300): (*machine_comments, extra_comment)},
            ),
            now=NOW,
        )
        assert preserved_sel.eligible == ()
        assert [(d.group.issue_number, d.reason) for d in preserved_sel.preserved] == [
            (300, "human-comment")
        ]


def test_paginated_human_comment_on_page_2_preserves_issue_via_github_actions(
    tmp_path: Path,
) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    gh = _ScriptedGh()
    gh.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(0, json.dumps([{"number": 300, "body": body}]), ""),
    )
    gh.route(
        (f"repos/{REPO}/issues/300",),
        GhResult(0, json.dumps(_issue_json(number=300, title=title, body=body, comments=2)), ""),
    )
    page_1 = json.dumps(
        [
            {
                "id": 10,
                "user": {"login": "factory[bot]", "type": "Bot"},
                "body": "Bot comment on page 1",
                "created_at": _iso(STALE_AT + 100),
            }
        ]
    )
    page_2 = json.dumps(
        [
            {
                "id": 11,
                "user": {"login": "alice", "type": "User"},
                "body": "Human comment on page 2",
                "created_at": _iso(STALE_AT + 200),
            }
        ]
    )
    gh.route(
        ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"),
        GhResult(0, page_1 + "\n" + page_2, ""),
    )
    actions = GitHubReviewActions(runner=gh)

    selection = followups.select_eligible_followups(actions, now=NOW)

    assert selection.complete is True
    assert selection.eligible == ()
    assert [(d.group.issue_number, d.reason) for d in selection.preserved] == [(300, "human-comment")]
    assert all("-X" not in call for call in gh.calls)


def test_incoming_dependencies_cover_pagination_cross_repo_fences_and_extra_tickets(
    tmp_path: Path,
) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title_page2, body_page2 = _insert_filing(db_path, ticket_id="41", comment_id="401", issue_number=300)
    title_xref, body_xref = _insert_filing(db_path, ticket_id="42", comment_id="402", issue_number=301)
    title_url, body_url = _insert_filing(db_path, ticket_id="43", comment_id="403", issue_number=302)
    title_linear, body_linear = _insert_filing(db_path, ticket_id="44", comment_id="404", issue_number=303)
    title_free, body_free = _insert_filing(db_path, ticket_id="45", comment_id="405", issue_number=304)

    body_304 = body_free + "\nDepends on: #304\n```\nDepends on: #304\n```"
    gh = _ScriptedGh()
    repo_page_1 = json.dumps(
        [
            {"number": 300, "body": body_page2},
            {"number": 301, "body": body_xref},
            {"number": 302, "body": body_url},
            {"number": 303, "body": body_linear},
            {"number": 304, "body": body_304},
            {"number": 500, "body": "```markdown\nDepends on: #304\n```"},
        ]
    )
    repo_page_2 = json.dumps(
        [
            {"number": 501, "body": "Unlabelled work.\nDepends on: #300"},
        ]
    )
    gh.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(0, repo_page_1 + "\n" + repo_page_2, ""),
    )
    gh.route(
        ("--paginate", f"repos/{OTHER_REPO}/issues?state=open&per_page=100"),
        GhResult(
            0,
            json.dumps(
                [
                    {"number": 700, "body": f"Depends on: {REPO}#301"},
                    {"number": 701, "body": f"Depends on: https://github.com/{REPO}/issues/302"},
                    {"number": 702, "body": "Depends on: #304"},
                ]
            ),
            "",
        ),
    )
    for num, title, body in (
        (300, title_page2, body_page2),
        (301, title_xref, body_xref),
        (302, title_url, body_url),
        (303, title_linear, body_linear),
        (304, title_free, body_304),
    ):
        gh.route(
            (f"repos/{REPO}/issues/{num}",),
            GhResult(0, json.dumps(_issue_json(number=num, title=title, body=body)), ""),
        )
    gh.route(
        ("--paginate", f"repos/{REPO}/issues/304/comments?per_page=100"),
        GhResult(0, "[]", ""),
    )

    actions = GitHubReviewActions(runner=gh)
    with sqlite3.connect(db_path) as conn:
        before_rows = conn.execute("SELECT * FROM followup_filings").fetchall()

    selection = followups.select_eligible_followups(
        actions,
        now=NOW,
        scope_repos=(REPO, OTHER_REPO),
        extra_open_tickets=lambda: (
            OpenTicketRef(Ref("linear", REPO, "ENG-99"), f"Depends on: {REPO}#303"),
        ),
    )

    with sqlite3.connect(db_path) as conn:
        after_rows = conn.execute("SELECT * FROM followup_filings").fetchall()
    assert after_rows == before_rows
    assert all("-X" not in call for call in gh.calls)
    assert selection.complete is True
    assert [d.group.issue_number for d in selection.eligible] == [304]
    assert {d.group.issue_number: d.reason for d in selection.preserved} == {
        300: "incoming-dependency",
        301: "incoming-dependency",
        302: "incoming-dependency",
        303: "incoming-dependency",
    }
    assert github_ref(REPO, 304) not in selection.referenced_by_open


def test_dependency_read_failure_defers_entire_pass_with_zero_eligible(tmp_path: Path) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    gh = _ScriptedGh()
    gh.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(1, "", "gh: server error (HTTP 502)\n"),
    )
    gh.route(
        (f"repos/{REPO}/issues/300",),
        GhResult(0, json.dumps(_issue_json(number=300, title=title, body=body)), ""),
    )
    actions = GitHubReviewActions(runner=gh)

    selection = followups.select_eligible_followups(actions, now=NOW)

    assert selection.complete is False
    assert selection.eligible == ()
    assert selection.preserved == ()
    assert selection.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in selection.deferred] == [(300, "read-error")]

    extra_fail = followups.select_eligible_followups(
        _FakeReader(issues={(REPO, 300): _snapshot(number=300, title=title, body=body)}),
        now=NOW,
        extra_open_tickets=lambda: (_ for _ in ()).throw(RuntimeError("linear timeout")),
    )
    assert extra_fail.complete is False
    assert extra_fail.eligible == ()
    assert extra_fail.dependency_error is not None


def test_per_issue_and_comment_read_failures_and_malformed_payloads_defer_cleanly(
    tmp_path: Path,
) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title_ok, body_ok = _insert_filing(db_path, ticket_id="50", comment_id="501", issue_number=350)
    title_bad_issue, body_bad_issue = _insert_filing(
        db_path, ticket_id="51", comment_id="502", issue_number=351
    )
    title_bad_comments, body_bad_comments = _insert_filing(
        db_path, ticket_id="52", comment_id="503", issue_number=352
    )
    title_malformed, body_malformed = _insert_filing(
        db_path, ticket_id="53", comment_id="504", issue_number=353
    )

    gh = _ScriptedGh()
    gh.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(
            0,
            json.dumps(
                [
                    {"number": 350, "body": body_ok},
                    {"number": 351, "body": body_bad_issue},
                    {"number": 352, "body": body_bad_comments},
                    {"number": 353, "body": body_malformed},
                ]
            ),
            "",
        ),
    )
    gh.route(
        (f"repos/{REPO}/issues/350",),
        GhResult(0, json.dumps(_issue_json(number=350, title=title_ok, body=body_ok)), ""),
    )
    gh.route(("--paginate", f"repos/{REPO}/issues/350/comments?per_page=100"), GhResult(0, "[]", ""))
    gh.route(
        (f"repos/{REPO}/issues/351",),
        GhResult(1, "", "gh: Bad Gateway (HTTP 502)\n"),
    )
    gh.route(
        (f"repos/{REPO}/issues/352",),
        GhResult(0, json.dumps(_issue_json(number=352, title=title_bad_comments, body=body_bad_comments)), ""),
    )
    gh.route(
        ("--paginate", f"repos/{REPO}/issues/352/comments?per_page=100"),
        GhResult(1, "", "gh: Internal Server Error (HTTP 500)\n"),
    )
    malformed = _issue_json(number=353, title=title_malformed, body=body_malformed)
    malformed["created_at"] = "not-a-timestamp"
    gh.route((f"repos/{REPO}/issues/353",), GhResult(0, json.dumps(malformed), ""))

    actions = GitHubReviewActions(runner=gh)
    selection = followups.select_eligible_followups(actions, now=NOW)

    assert selection.complete is False
    assert selection.dependency_error is None
    assert [d.group.issue_number for d in selection.eligible] == [350]
    assert {d.issue_number: d.reason for d in selection.deferred} == {
        351: "read-error",
        352: "read-error",
        353: "read-error",
    }

    with pytest.raises(GitHubAdapterError):
        actions.read_followup_issue(REPO, 353)

    bad_labels = _issue_json(number=354, title=title_bad_issue, body=body_bad_issue)
    bad_labels["labels"] = "not-a-list"
    gh.route((f"repos/{REPO}/issues/354",), GhResult(0, json.dumps(bad_labels), ""))
    with pytest.raises(GitHubAdapterError):
        actions.read_followup_issue(REPO, 354)

    dup_comments = [
        {"id": 1, "user": {"login": "bot[bot]", "type": "Bot"}, "body": "a", "created_at": _iso(STALE_AT)},
        {"id": 1, "user": {"login": "bot[bot]", "type": "Bot"}, "body": "b", "created_at": _iso(STALE_AT + 1)},
    ]
    gh.route(
        ("--paginate", f"repos/{REPO}/issues/354/comments?per_page=100"),
        GhResult(0, json.dumps(dup_comments), ""),
    )
    with pytest.raises(GitHubAdapterError):
        actions.list_followup_comments(REPO, 354)


def test_github_actions_boundary_handles_deleted_user_transferred_repo_and_paginated_duplicates(
    tmp_path: Path,
) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title_ghost, body_ghost = _insert_filing(db_path, ticket_id="60", comment_id="601", issue_number=360)
    title_moved, body_moved = _insert_filing(db_path, ticket_id="61", comment_id="602", issue_number=361)
    title_pr_dep, body_pr_dep = _insert_filing(db_path, ticket_id="62", comment_id="603", issue_number=362)
    title_custom, body_custom = _insert_filing(db_path, ticket_id="63", comment_id="604", issue_number=363)
    _, _, addition_custom = _followup_payload(pr=63, round_number=5, comment_id="605")
    _insert_filing(
        db_path,
        ticket_id="63",
        comment_id="605",
        round_number=5,
        title="Follow-ups from #63 r5",
        body=body_custom,
        issue_number=363,
        addition=addition_custom,
    )

    gh = _ScriptedGh()
    open_page_1 = json.dumps(
        [
            {"number": 360, "body": body_ghost},
            {"number": 362, "body": body_pr_dep},
            {"number": 363, "body": body_custom},
            {"number": 800, "body": "Depends on: #362", "pull_request": {"url": "https://example/800"}},
        ]
    )
    open_page_2 = json.dumps(
        [
            {"number": 801, "body": None},
        ]
    )
    gh.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(0, open_page_1 + "\n" + open_page_2, ""),
    )
    gh.route(
        (f"repos/{REPO}/issues/360",),
        GhResult(
            0, json.dumps(_issue_json(number=360, title=title_ghost, body=body_ghost, comments=1)), ""
        ),
    )
    gh.route(
        ("--paginate", f"repos/{REPO}/issues/360/comments?per_page=100"),
        GhResult(
            0,
            json.dumps(
                [
                    {
                        "id": 91,
                        "user": None,
                        "body": "Deleted user comment",
                        "created_at": _iso(STALE_AT + 10),
                    }
                ]
            ),
            "",
        ),
    )
    gh.route(
        (f"repos/{REPO}/issues/361",),
        GhResult(
            0,
            json.dumps(_issue_json(repo=OTHER_REPO, number=361, title=title_moved, body=body_moved)),
            "",
        ),
    )
    gh.route(
        (f"repos/{REPO}/issues/362",),
        GhResult(0, json.dumps(_issue_json(number=362, title=title_pr_dep, body=body_pr_dep)), ""),
    )
    gh.route(
        (f"repos/{REPO}/issues/363",),
        GhResult(
            0,
            json.dumps(
                _issue_json(
                    number=363,
                    title=title_custom,
                    body=body_custom,
                    author="original-bot",
                    author_type="User",
                    comments=1,
                )
            ),
            "",
        ),
    )
    gh.route(
        ("--paginate", f"repos/{REPO}/issues/363/comments?per_page=100"),
        GhResult(
            0,
            json.dumps(
                [
                    {
                        "id": 92,
                        "user": {"login": "second-factory-login", "type": "User"},
                        "body": addition_custom,
                        "created_at": _iso(STALE_AT + 20),
                    }
                ]
            ),
            "",
        ),
    )

    actions = GitHubReviewActions(runner=gh)
    assert isinstance(actions, FollowupReadClient)
    open_refs = actions.list_open_tickets(REPO)
    assert [ref.ref for ref in open_refs] == [
        github_ref(REPO, 360),
        github_ref(REPO, 362),
        github_ref(REPO, 363),
        github_ref(REPO, 800),
        github_ref(REPO, 801),
    ]

    selection = followups.select_eligible_followups(
        actions,
        now=NOW,
        intake_labels={REPO.upper(): "custom:ready"},
        factory_logins=("second-factory-login",),
    )

    assert selection.complete is True
    assert [d.group.issue_number for d in selection.eligible] == [363]
    assert {d.group.issue_number: d.reason for d in selection.preserved} == {
        360: "human-comment",
        361: "provenance-mismatch",
        362: "incoming-dependency",
    }

    bad_user = _issue_json(number=364, title=title_custom, body=body_custom)
    bad_user["user"] = "not-an-object"
    gh.route((f"repos/{REPO}/issues/364",), GhResult(0, json.dumps(bad_user), ""))
    with pytest.raises(GitHubAdapterError):
        actions.read_followup_issue(REPO, 364)

    gh.route(
        ("--paginate", f"repos/{OTHER_REPO}/issues?state=open&per_page=100"),
        GhResult(0, json.dumps([{"number": 1, "body": 123}]), ""),
    )
    with pytest.raises(GitHubAdapterError):
        actions.list_open_tickets(OTHER_REPO)


def test_empty_filings_makes_no_reads_and_default_clock_is_used(tmp_path: Path) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    reader = _FakeReader()

    empty_selection = followups.select_eligible_followups(reader)

    assert empty_selection.complete is True
    assert empty_selection.eligible == ()
    assert empty_selection.preserved == ()
    assert empty_selection.deferred == ()
    assert reader.open_ticket_reads == []

    title, body = _insert_filing(db_path, ticket_id="70", comment_id="701", issue_number=370)
    reader.issues[(REPO, 370)] = _snapshot(number=370, title=title, body=body, created_at=STALE_AT)
    default_clock_selection = followups.select_eligible_followups(reader)
    assert [d.group.issue_number for d in default_clock_selection.eligible] == [370]


def test_conflicting_paginated_open_ticket_and_missing_body_defer_dependency_pass(
    tmp_path: Path,
) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="80", comment_id="801", issue_number=300)

    gh_conflict = _ScriptedGh()
    gh_conflict.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(
            0,
            json.dumps([{"number": 301, "body": ""}])
            + "\n"
            + json.dumps([{"number": 301, "body": "Depends on: #300"}]),
            "",
        ),
    )
    gh_conflict.route(
        (f"repos/{REPO}/issues/300",),
        GhResult(0, json.dumps(_issue_json(number=300, title=title, body=body)), ""),
    )
    gh_conflict.route(
        ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"),
        GhResult(0, "[]", ""),
    )

    conflict_sel = followups.select_eligible_followups(GitHubReviewActions(runner=gh_conflict), now=NOW)
    assert conflict_sel.complete is False
    assert conflict_sel.eligible == ()
    assert conflict_sel.preserved == ()
    assert conflict_sel.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in conflict_sel.deferred] == [(300, "read-error")]

    gh_missing_open_body = _ScriptedGh()
    gh_missing_open_body.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(0, json.dumps([{"number": 301}]), ""),
    )
    gh_missing_open_body.route(
        (f"repos/{REPO}/issues/300",),
        GhResult(0, json.dumps(_issue_json(number=300, title=title, body=body)), ""),
    )
    gh_missing_open_body.route(
        ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"),
        GhResult(0, "[]", ""),
    )

    missing_open_sel = followups.select_eligible_followups(
        GitHubReviewActions(runner=gh_missing_open_body), now=NOW
    )
    assert missing_open_sel.complete is False
    assert missing_open_sel.eligible == ()
    assert missing_open_sel.preserved == ()
    assert missing_open_sel.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in missing_open_sel.deferred] == [(300, "read-error")]

    gh_missing_issue_body = _ScriptedGh()
    gh_missing_issue_body.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(0, "[]", ""),
    )
    issue_no_body = _issue_json(number=300, title=title, body=body)
    del issue_no_body["body"]
    gh_missing_issue_body.route(
        (f"repos/{REPO}/issues/300",),
        GhResult(0, json.dumps(issue_no_body), ""),
    )
    missing_issue_sel = followups.select_eligible_followups(
        GitHubReviewActions(runner=gh_missing_issue_body), now=NOW
    )
    assert missing_issue_sel.complete is False
    assert missing_issue_sel.eligible == ()
    assert missing_issue_sel.preserved == ()
    assert [(d.issue_number, d.reason) for d in missing_issue_sel.deferred] == [(300, "read-error")]

    reader_conflict = _FakeReader(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body)},
        open_tickets={
            REPO: (
                OpenTicketRef(github_ref(REPO, 301), ""),
                OpenTicketRef(github_ref(REPO, 301), "Depends on: #300"),
            )
        },
    )
    fake_conflict_sel = followups.select_eligible_followups(reader_conflict, now=NOW)
    assert fake_conflict_sel.complete is False
    assert fake_conflict_sel.eligible == ()
    assert fake_conflict_sel.dependency_error is not None

    bad_extra_sel = followups.select_eligible_followups(
        _FakeReader(issues={(REPO, 300): _snapshot(number=300, title=title, body=body)}),
        now=NOW,
        extra_open_tickets=lambda: (OpenTicketRef(Ref("linear", OTHER_REPO, "ENG-1"), None),),
    )
    assert bad_extra_sel.complete is False
    assert bad_extra_sel.eligible == ()
    assert bad_extra_sel.dependency_error is not None


def test_comment_count_mismatch_and_missing_count_defer_candidate(tmp_path: Path) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="81", comment_id="811", issue_number=300)

    gh_short = _ScriptedGh()
    gh_short.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(0, json.dumps([{"number": 300, "body": body}]), ""),
    )
    issue_101 = _issue_json(number=300, title=title, body=body)
    issue_101["comments"] = 101
    gh_short.route((f"repos/{REPO}/issues/300",), GhResult(0, json.dumps(issue_101), ""))
    bot_page = [
        {
            "id": index,
            "user": {"login": "factory[bot]", "type": "Bot"},
            "body": f"Bot note {index}",
            "created_at": _iso(STALE_AT + index),
        }
        for index in range(1, 101)
    ]
    gh_short.route(
        ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"),
        GhResult(0, json.dumps(bot_page) + "\n[]", ""),
    )

    short_sel = followups.select_eligible_followups(GitHubReviewActions(runner=gh_short), now=NOW)
    assert short_sel.complete is False
    assert short_sel.eligible == ()
    assert short_sel.preserved == ()
    assert [(d.issue_number, d.reason) for d in short_sel.deferred] == [(300, "read-error")]

    gh_extra = _ScriptedGh()
    gh_extra.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(0, json.dumps([{"number": 300, "body": body}]), ""),
    )
    issue_zero = _issue_json(number=300, title=title, body=body)
    issue_zero["comments"] = 0
    gh_extra.route((f"repos/{REPO}/issues/300",), GhResult(0, json.dumps(issue_zero), ""))
    gh_extra.route(
        ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"),
        GhResult(
            0,
            json.dumps(
                [
                    {
                        "id": 1,
                        "user": {"login": "factory[bot]", "type": "Bot"},
                        "body": "Late bot note",
                        "created_at": _iso(STALE_AT + 1),
                    }
                ]
            ),
            "",
        ),
    )

    extra_sel = followups.select_eligible_followups(GitHubReviewActions(runner=gh_extra), now=NOW)
    assert extra_sel.complete is False
    assert extra_sel.eligible == ()
    assert [(d.issue_number, d.reason) for d in extra_sel.deferred] == [(300, "read-error")]

    gh_missing_count = _ScriptedGh()
    gh_missing_count.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(0, json.dumps([{"number": 300, "body": body}]), ""),
    )
    issue_no_count = _issue_json(number=300, title=title, body=body)
    issue_no_count.pop("comments", None)
    gh_missing_count.route(
        (f"repos/{REPO}/issues/300",), GhResult(0, json.dumps(issue_no_count), "")
    )
    missing_count_sel = followups.select_eligible_followups(
        GitHubReviewActions(runner=gh_missing_count), now=NOW
    )
    assert missing_count_sel.complete is False
    assert missing_count_sel.eligible == ()
    assert [(d.issue_number, d.reason) for d in missing_count_sel.deferred] == [(300, "read-error")]

    dup_reader = _FakeReader(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body)},
        comments={
            (REPO, 300): (
                FollowupIssueComment("1", "factory[bot]", "Bot", "a", STALE_AT + 1),
                FollowupIssueComment("1", "factory[bot]", "Bot", "a", STALE_AT + 1),
            )
        },
    )
    dup_sel = followups.select_eligible_followups(dup_reader, now=NOW)
    assert dup_sel.complete is False
    assert dup_sel.eligible == ()
    assert [(d.issue_number, d.reason) for d in dup_sel.deferred] == [(300, "read-error")]

    direct = evaluate_followup_eligibility(
        FollowupFilingGroup(
            repo=REPO,
            issue_number=300,
            ticket_ids=("81",),
            comment_ids=("811",),
            titles=(title,),
            additions=(("811", None),),
        ),
        FollowupIssueSnapshot(
            repo=REPO,
            number=300,
            state="open",
            is_pull_request=False,
            title=title,
            body=body,
            labels=(),
            created_at=STALE_AT,
            author="factory-bot",
            author_type="User",
            comment_count=101,
        ),
        tuple(
            FollowupIssueComment(
                str(index), "factory[bot]", "Bot", f"Bot note {index}", STALE_AT + index
            )
            for index in range(1, 101)
        ),
        referenced_by_open=frozenset(),
        now=NOW,
    )
    assert direct.eligible is False
    assert direct.reason == "comment-count-mismatch"


def test_configured_linear_project_requires_extra_open_tickets_or_defers(tmp_path: Path) -> None:
    projects = (
        Project(repo=REPO),
        Project(repo=OTHER_REPO, linear_project_ids=frozenset({"lin-proj-1"})),
    )
    followups, db_path = _make_followups(tmp_path, now=NOW, projects=projects)
    title, body = _insert_filing(db_path, ticket_id="82", comment_id="821", issue_number=300)
    reader = _FakeReader(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body),), OTHER_REPO: ()},
    )

    missing_linear = followups.select_eligible_followups(reader, now=NOW)
    assert missing_linear.complete is False
    assert missing_linear.eligible == ()
    assert missing_linear.preserved == ()
    assert missing_linear.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in missing_linear.deferred] == [
        (300, "incomplete-scope")
    ]

    narrowed_scope = followups.select_eligible_followups(reader, now=NOW, scope_repos=(REPO,))
    assert narrowed_scope.complete is False
    assert narrowed_scope.eligible == ()
    assert narrowed_scope.dependency_error is not None

    supplied = followups.select_eligible_followups(
        reader,
        now=NOW,
        extra_open_tickets=lambda: (
            OpenTicketRef(Ref("linear", OTHER_REPO, "ENG-99"), f"Depends on: {REPO}#300"),
        ),
    )
    assert supplied.complete is True
    assert supplied.eligible == ()
    assert [(d.group.issue_number, d.reason) for d in supplied.preserved] == [
        (300, "incoming-dependency")
    ]
    assert supplied.deferred == ()
    assert OTHER_REPO in reader.open_ticket_reads

    gh_only_dir = tmp_path / "gh-only"
    gh_only_dir.mkdir()
    gh_only_projects = (Project(repo=REPO), Project(repo=OTHER_REPO))
    gh_followups, gh_db = _make_followups(gh_only_dir, now=NOW, projects=gh_only_projects)
    gh_title, gh_body = _insert_filing(gh_db, ticket_id="83", comment_id="831", issue_number=300)
    gh_reader = _FakeReader(
        issues={(REPO, 300): _snapshot(number=300, title=gh_title, body=gh_body)},
        open_tickets={
            REPO: (OpenTicketRef(github_ref(REPO, 300), gh_body),),
            OTHER_REPO: (OpenTicketRef(github_ref(OTHER_REPO, 700), f"Depends on: {REPO}#300"),),
        },
    )
    gh_narrowed = gh_followups.select_eligible_followups(gh_reader, now=NOW, scope_repos=(REPO,))
    assert gh_narrowed.complete is True
    assert gh_narrowed.eligible == ()
    assert [(d.group.issue_number, d.reason) for d in gh_narrowed.preserved] == [
        (300, "incoming-dependency")
    ]

    intake_dir = tmp_path / "linear-intake"
    intake_dir.mkdir()
    intake_projects = (
        Project(repo=REPO),
        Project(repo=OTHER_REPO, intake=Intake(linear_state="Ready")),
    )
    intake_followups, intake_db = _make_followups(intake_dir, now=NOW, projects=intake_projects)
    intake_title, intake_body = _insert_filing(
        intake_db, ticket_id="84", comment_id="841", issue_number=300
    )
    intake_reader = _FakeReader(
        issues={(REPO, 300): _snapshot(number=300, title=intake_title, body=intake_body)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), intake_body),), OTHER_REPO: ()},
    )
    intake_missing = intake_followups.select_eligible_followups(intake_reader, now=NOW)
    assert intake_missing.complete is False
    assert intake_missing.eligible == ()
    assert intake_missing.preserved == ()
    assert intake_missing.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in intake_missing.deferred] == [
        (300, "incomplete-scope")
    ]


def test_depends_on_after_mismatched_markdown_fence_preserves_followup(tmp_path: Path) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="84", comment_id="841", issue_number=300)
    reader = _FakeReader(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body)},
        open_tickets={
            REPO: (
                OpenTicketRef(github_ref(REPO, 300), body),
                OpenTicketRef(
                    github_ref(REPO, 301),
                    "~~~~markdown\n```\n~~~~\nDepends on: #300",
                ),
            )
        },
    )

    selection = followups.select_eligible_followups(reader, now=NOW)
    assert selection.complete is True
    assert selection.eligible == ()
    assert [(d.group.issue_number, d.reason) for d in selection.preserved] == [
        (300, "incoming-dependency")
    ]
    assert selection.deferred == ()


def test_paginated_unchanged_duplicate_open_tickets_fail_and_defer(tmp_path: Path) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="85", comment_id="851", issue_number=300)

    page_1 = [{"number": num, "body": body if num == 300 else ""} for num in range(399, 299, -1)]
    page_2 = [{"number": 300, "body": body}, {"number": 299, "body": ""}]
    gh = _ScriptedGh()
    gh.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(0, json.dumps(page_1) + "\n" + json.dumps(page_2), ""),
    )
    gh.route(
        (f"repos/{REPO}/issues/300",),
        GhResult(0, json.dumps(_issue_json(number=300, title=title, body=body)), ""),
    )
    actions = GitHubReviewActions(runner=gh)
    with pytest.raises(GitHubAdapterError, match="open issue #300 is listed twice"):
        actions.list_open_tickets(REPO)

    gh_sel = followups.select_eligible_followups(actions, now=NOW)
    assert gh_sel.complete is False
    assert gh_sel.eligible == ()
    assert gh_sel.preserved == ()
    assert gh_sel.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in gh_sel.deferred] == [(300, "read-error")]

    fake_dup = _FakeReader(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body)},
        open_tickets={
            REPO: (
                OpenTicketRef(github_ref(REPO, 300), body),
                OpenTicketRef(github_ref(REPO, 300), body),
            )
        },
    )
    fake_sel = followups.select_eligible_followups(fake_dup, now=NOW)
    assert fake_sel.complete is False
    assert fake_sel.eligible == ()
    assert fake_sel.preserved == ()
    assert fake_sel.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in fake_sel.deferred] == [(300, "read-error")]

    extra_self_dup = followups.select_eligible_followups(
        _FakeReader(issues={(REPO, 300): _snapshot(number=300, title=title, body=body)}),
        now=NOW,
        extra_open_tickets=lambda: (
            OpenTicketRef(Ref("linear", REPO, "ENG-1"), ""),
            OpenTicketRef(Ref("linear", REPO, "ENG-1"), ""),
        ),
    )
    assert extra_self_dup.complete is False
    assert extra_self_dup.eligible == ()
    assert extra_self_dup.preserved == ()
    assert extra_self_dup.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in extra_self_dup.deferred] == [(300, "read-error")]

    extra_overlap_dup = followups.select_eligible_followups(
        _FakeReader(
            issues={(REPO, 300): _snapshot(number=300, title=title, body=body)},
            open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body),)},
        ),
        now=NOW,
        extra_open_tickets=lambda: (OpenTicketRef(github_ref(REPO, 300), body),),
    )
    assert extra_overlap_dup.complete is False
    assert extra_overlap_dup.eligible == ()
    assert extra_overlap_dup.preserved == ()
    assert extra_overlap_dup.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in extra_overlap_dup.deferred] == [(300, "read-error")]


def test_live_candidate_body_drift_and_unlisted_open_candidate_defer_pass(
    tmp_path: Path,
) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title_300, body_300 = _insert_filing(db_path, ticket_id="86", comment_id="861", issue_number=300)
    title_301, body_301 = _insert_filing(db_path, ticket_id="87", comment_id="871", issue_number=301)

    dep_drift_reader = _FakeReader(
        issues={
            (REPO, 300): _snapshot(number=300, title=title_300, body=body_300),
            (REPO, 301): _snapshot(
                number=301, title=title_301, body=body_301 + "\nDepends on: #300"
            ),
        },
        open_tickets={
            REPO: (
                OpenTicketRef(github_ref(REPO, 300), body_300),
                OpenTicketRef(github_ref(REPO, 301), body_301),
            )
        },
    )
    dep_drift = followups.select_eligible_followups(dep_drift_reader, now=NOW)
    assert dep_drift.complete is False
    assert dep_drift.eligible == ()
    assert dep_drift.preserved == ()
    assert dep_drift.dependency_error is not None
    assert f"{REPO}#301" in dep_drift.dependency_error
    assert [(d.issue_number, d.reason) for d in dep_drift.deferred] == [
        (300, "read-error"),
        (301, "read-error"),
    ]
    assert dep_drift_reader.comment_reads == []

    other_drift_reader = _FakeReader(
        issues={
            (REPO, 300): _snapshot(number=300, title=title_300, body=body_300),
            (REPO, 301): _snapshot(
                number=301, title=title_301, body=body_301 + "\nEdited after listing."
            ),
        },
        open_tickets={
            REPO: (
                OpenTicketRef(github_ref(REPO, 300), body_300),
                OpenTicketRef(github_ref(REPO, 301), body_301),
            )
        },
    )
    other_drift = followups.select_eligible_followups(other_drift_reader, now=NOW)
    assert other_drift.complete is False
    assert other_drift.eligible == ()
    assert other_drift.preserved == ()
    assert other_drift.dependency_error is not None
    assert f"{REPO}#301" in other_drift.dependency_error
    assert [(d.issue_number, d.reason) for d in other_drift.deferred] == [
        (300, "read-error"),
        (301, "read-error"),
    ]
    assert other_drift_reader.comment_reads == []

    unlisted_reader = _FakeReader(
        issues={
            (REPO, 300): _snapshot(number=300, title=title_300, body=body_300),
            (REPO, 301): _snapshot(
                number=301, title=title_301, body=body_301 + "\nDepends on: #300"
            ),
        },
        open_tickets={
            REPO: (OpenTicketRef(github_ref(REPO, 300), body_300),),
        },
    )
    unlisted = followups.select_eligible_followups(unlisted_reader, now=NOW)
    assert unlisted.complete is False
    assert unlisted.eligible == ()
    assert unlisted.preserved == ()
    assert unlisted.dependency_error is not None
    assert f"{REPO}#301" in unlisted.dependency_error
    assert [(d.issue_number, d.reason) for d in unlisted.deferred] == [
        (300, "read-error"),
        (301, "read-error"),
    ]
    assert unlisted_reader.comment_reads == []


def test_open_inventory_inconsistencies_and_pagination_drift_defer_pass(tmp_path: Path) -> None:
    case_a_dir = tmp_path / "f1a"
    case_a_dir.mkdir()
    followups_a, db_a = _make_followups(case_a_dir, now=NOW)
    title_300, body_300 = _insert_filing(db_a, ticket_id="91", comment_id="911", issue_number=300)
    title_402, body_402 = _insert_filing(db_a, ticket_id="92", comment_id="912", issue_number=402)
    page_1 = [{"number": num, "body": body_402 if num == 402 else ""} for num in range(402, 302, -1)]
    page_2 = [{"number": 301, "body": ""}, {"number": 300, "body": body_300}]
    gh_a = _ScriptedGh()
    gh_a.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(0, json.dumps(page_1) + "\n" + json.dumps(page_2), ""),
    )
    gh_a.route(
        (f"repos/{REPO}/issues/402",),
        GhResult(0, json.dumps(_issue_json(number=402, state="closed", title=title_402, body=body_402)), ""),
    )
    gh_a.route(
        (f"repos/{REPO}/issues/300",),
        GhResult(0, json.dumps(_issue_json(number=300, state="open", title=title_300, body=body_300)), ""),
    )
    gh_a.route(
        ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"),
        GhResult(0, "[]", ""),
    )
    sel_a = followups_a.select_eligible_followups(GitHubReviewActions(runner=gh_a), now=NOW)
    assert sel_a.complete is False
    assert sel_a.eligible == ()
    assert sel_a.preserved == ()
    assert sel_a.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in sel_a.deferred] == [
        (300, "read-error"),
        (402, "read-error"),
    ]

    case_b_dir = tmp_path / "f1b"
    case_b_dir.mkdir()
    followups_b, db_b = _make_followups(case_b_dir, now=NOW)
    title_299, body_299 = _insert_filing(db_b, ticket_id="93", comment_id="913", issue_number=299)
    title_300_b, body_300_b = _insert_filing(db_b, ticket_id="94", comment_id="914", issue_number=300)
    reader_b = _FakeReader(
        issues={
            (REPO, 299): _snapshot(number=299, title=title_299, body=body_299),
            (REPO, 300): _snapshot(number=300, title=title_300_b, body=body_300_b),
        },
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body_300_b),)},
    )
    sel_b = followups_b.select_eligible_followups(reader_b, now=NOW)
    assert sel_b.complete is False
    assert sel_b.eligible == ()
    assert sel_b.preserved == ()
    assert sel_b.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in sel_b.deferred] == [
        (299, "read-error"),
        (300, "read-error"),
    ]

    case_c_dir = tmp_path / "f1c"
    case_c_dir.mkdir()
    followups_c, db_c = _make_followups(case_c_dir, now=NOW)
    title_300_c, body_300_c = _insert_filing(db_c, ticket_id="95", comment_id="915", issue_number=300)
    calls_c: list[tuple[str, ...]] = []
    list_calls = 0

    def stateful_gh(argv: Sequence[str], timeout: float) -> GhResult:
        nonlocal list_calls
        assert timeout > 0
        items = list(argv)
        assert items[: len(GH)] == list(GH)
        rest = tuple(items[len(GH) :])
        assert rest[0] == "api"
        key = rest[1:]
        calls_c.append(key)
        if key[-1] == f"repos/{REPO}/issues?state=open&per_page=100":
            list_calls += 1
            if list_calls == 1:
                p1 = [{"number": num, "body": ""} for num in range(402, 302, -1)]
                p2 = [{"number": 301, "body": ""}, {"number": 300, "body": body_300_c}]
                return GhResult(0, json.dumps(p1) + "\n" + json.dumps(p2), "")
            p1 = [
                {"number": num, "body": "Depends on: #300" if num == 302 else ""}
                for num in range(401, 301, -1)
            ]
            p2 = [{"number": 301, "body": ""}, {"number": 300, "body": body_300_c}]
            return GhResult(0, json.dumps(p1) + "\n" + json.dumps(p2), "")
        if key[-1] == f"repos/{REPO}/issues/300":
            return GhResult(
                0, json.dumps(_issue_json(number=300, title=title_300_c, body=body_300_c)), ""
            )
        if key[-1] == f"repos/{REPO}/issues/300/comments?per_page=100":
            return GhResult(0, "[]", "")
        raise AssertionError(f"unexpected gh call: {key}")

    actions_c = GitHubReviewActions(runner=stateful_gh, cache_ttl="30s")
    sel_c = followups_c.select_eligible_followups(actions_c, now=NOW)
    assert sel_c.complete is False
    assert sel_c.eligible == ()
    assert sel_c.preserved == ()
    assert sel_c.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in sel_c.deferred] == [(300, "read-error")]
    assert list_calls == 2
    actions_c.read_followup_issue(REPO, 300)
    actions_c.list_followup_comments(REPO, 300)
    assert all("--cache" not in call for call in calls_c)

    gh_non_open = _ScriptedGh()
    gh_non_open.route(
        ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"),
        GhResult(0, json.dumps([{"number": 301, "state": "closed", "body": ""}]), ""),
    )
    with pytest.raises(GitHubAdapterError):
        GitHubReviewActions(runner=gh_non_open).list_open_tickets(REPO)

    case_d_dir = tmp_path / "f1d"
    case_d_dir.mkdir()
    followups_d, db_d = _make_followups(case_d_dir, now=NOW)
    title_300_d, body_300_d = _insert_filing(db_d, ticket_id="96", comment_id="916", issue_number=300)
    title_301_d, body_301_d = _insert_filing(db_d, ticket_id="97", comment_id="917", issue_number=301)
    reader_d = _FakeReader(
        issues={
            (REPO, 300): _snapshot(number=300, title=title_300_d, body=body_300_d),
            (REPO, 301): _snapshot(repo=OTHER_REPO, number=301, title=title_301_d, body=body_301_d),
        },
        open_tickets={
            REPO: (
                OpenTicketRef(github_ref(REPO, 300), body_300_d),
                OpenTicketRef(github_ref(REPO, 301), body_301_d),
            )
        },
    )
    sel_d = followups_d.select_eligible_followups(reader_d, now=NOW)
    assert sel_d.complete is False
    assert sel_d.eligible == ()
    assert sel_d.preserved == ()
    assert sel_d.dependency_error is not None
    assert [(d.issue_number, d.reason) for d in sel_d.deferred] == [
        (300, "read-error"),
        (301, "read-error"),
    ]


def test_depends_on_after_link_title_comment_delimiter_preserves_followup(tmp_path: Path) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="98", comment_id="918", issue_number=300)
    reader = _FakeReader(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body)},
        open_tickets={
            REPO: (
                OpenTicketRef(github_ref(REPO, 300), body),
                OpenTicketRef(
                    github_ref(REPO, 301),
                    'See [comment syntax](https://example.org "Start with <!--").\n\nDepends on: #300',
                ),
            )
        },
    )

    selection = followups.select_eligible_followups(reader, now=NOW)
    assert selection.complete is True
    assert selection.eligible == ()
    assert [(d.group.issue_number, d.reason) for d in selection.preserved] == [
        (300, "incoming-dependency")
    ]
    assert selection.deferred == ()


def test_html_comment_fenced_dependency_does_not_preserve_followup_and_split_record_still_works(
    tmp_path: Path,
) -> None:
    followups, db_path = _make_followups(tmp_path, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="88", comment_id="881", issue_number=300)
    hidden_body = "<!-- template example\n```\nDepends on: #300\n```\n-->\nDepends on: none\n"
    reader = _FakeReader(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body)},
        open_tickets={
            REPO: (
                OpenTicketRef(github_ref(REPO, 300), body),
                OpenTicketRef(github_ref(REPO, 301), hidden_body),
            )
        },
    )

    selection = followups.select_eligible_followups(reader, now=NOW)
    assert selection.complete is True
    assert [(d.group.issue_number, d.reason) for d in selection.eligible] == [(300, "eligible")]
    assert selection.preserved == ()
    assert github_ref(REPO, 300) not in selection.referenced_by_open
    assert (
        split_record("Split filed.\n\n<!-- orch-split-link plan=999 -->\n")
        == "<!-- orch-split-link plan=999 -->"
    )


def test_configured_natural_intake_label_and_multiple_intake_labels_preserve_followups(
    tmp_path: Path,
) -> None:
    project = Project(
        repo=REPO, intake=Intake(label="factory:ready", natural_label="intake-clarify")
    )
    followups, db_path = _make_followups(tmp_path, now=NOW, projects=(project,))
    title, body = _insert_filing(db_path, ticket_id="89", comment_id="891", issue_number=300)

    for labels in (("intake-clarify",), ("Intake-Clarify",)):
        reader = _FakeReader(
            issues={(REPO, 300): _snapshot(number=300, title=title, body=body, labels=labels)}
        )
        selection = followups.select_eligible_followups(reader, now=NOW)
        assert selection.complete is True
        assert selection.eligible == ()
        assert [(d.group.issue_number, d.reason) for d in selection.preserved] == [
            (300, "promotion-label")
        ]
        assert reader.comment_reads == []

    for label in ("custom:ready", "factory:ready", "intake-clarify"):
        reader = _FakeReader(
            issues={(REPO, 300): _snapshot(number=300, title=title, body=body, labels=(label,))}
        )
        selection = followups.select_eligible_followups(
            reader, now=NOW, intake_labels={REPO: "custom:ready"}
        )
        assert selection.complete is True
        assert selection.eligible == ()
        assert [(d.group.issue_number, d.reason) for d in selection.preserved] == [
            (300, "promotion-label")
        ]
        assert reader.comment_reads == []

    for label in ("custom:ready", "custom:clarify"):
        reader = _FakeReader(
            issues={(REPO, 300): _snapshot(number=300, title=title, body=body, labels=(label,))}
        )
        selection = followups.select_eligible_followups(
            reader, now=NOW, intake_labels={REPO: ("custom:ready", "custom:clarify")}
        )
        assert selection.complete is True
        assert selection.eligible == ()
        assert [(d.group.issue_number, d.reason) for d in selection.preserved] == [
            (300, "promotion-label")
        ]
        assert reader.comment_reads == []

    natural_only_dir = tmp_path / "natural-only"
    natural_only_dir.mkdir()
    natural_only = Project(repo=REPO, intake=Intake(label=None, natural_label="factory:idea"))
    nat_followups, nat_db = _make_followups(natural_only_dir, now=NOW, projects=(natural_only,))
    nat_title, nat_body = _insert_filing(nat_db, ticket_id="90", comment_id="901", issue_number=300)
    for label in ("factory:idea", "factory:ready"):
        nat_reader = _FakeReader(
            issues={
                (REPO, 300): _snapshot(number=300, title=nat_title, body=nat_body, labels=(label,))
            }
        )
        nat_sel = nat_followups.select_eligible_followups(nat_reader, now=NOW)
        assert nat_sel.complete is True
        assert nat_sel.eligible == ()
        assert [(d.group.issue_number, d.reason) for d in nat_sel.preserved] == [
            (300, "promotion-label")
        ]
        assert nat_reader.comment_reads == []

    group = FollowupFilingGroup(
        repo=REPO,
        issue_number=300,
        ticket_ids=("89",),
        comment_ids=("891",),
        titles=(title,),
        additions=(("891", None),),
    )
    for label in ("queue:ready", "intake-clarify"):
        issue = _snapshot(number=300, title=title, body=body, labels=(label,))
        direct = evaluate_followup_eligibility(
            group,
            issue,
            (),
            referenced_by_open=frozenset(),
            now=NOW,
            intake_labels=("queue:ready", "intake-clarify"),
        )
        assert direct.eligible is False
        assert direct.reason == "promotion-label"

        direct_reader = _FakeReader(issues={(REPO, 300): issue})
        checked = followups.check_candidate(
            group,
            direct_reader,
            referenced_by_open=frozenset(),
            now=NOW,
            intake_labels=("queue:ready", "intake-clarify"),
        )
        assert checked.eligible is False
        assert checked.reason == "promotion-label"
        assert direct_reader.comment_reads == []


def test_auto_close_policy_schedule_and_comment_attribution() -> None:
    marker = auto_close_marker("Owner/Repo", 300)
    assert marker == "<!-- orch-followup-autoclose repo=owner/repo issue=300 -->"
    body = auto_close_comment("Owner/Repo", 300)
    assert FOLLOWUP_AUTO_CLOSE_NOTICE in body
    assert "14-day" in body
    assert "`factory:ready`" in body
    assert body.endswith(marker)

    assert sweep_retry_backoff_seconds(0) == FOLLOWUP_SWEEP_RETRY_BASE_SECONDS
    assert sweep_retry_backoff_seconds(1) == FOLLOWUP_SWEEP_RETRY_BASE_SECONDS
    assert sweep_retry_backoff_seconds(2) == FOLLOWUP_SWEEP_RETRY_BASE_SECONDS * 2
    assert sweep_retry_backoff_seconds(3) == FOLLOWUP_SWEEP_RETRY_BASE_SECONDS * 4
    assert sweep_retry_backoff_seconds(20) == FOLLOWUP_SWEEP_RETRY_MAX_SECONDS

    initial = FollowupSweepSchedule()
    assert initial.is_due(NOW) is True

    done = initial.on_complete(NOW)
    assert done == FollowupSweepSchedule(last_completed_at=NOW, retry_at=None, failures=0)
    assert done.is_due(NOW + FOLLOWUP_SWEEP_SECONDS - 1) is False
    assert done.is_due(NOW + FOLLOWUP_SWEEP_SECONDS) is True

    first_fail = done.on_incomplete(NOW + FOLLOWUP_SWEEP_SECONDS)
    assert first_fail.last_completed_at == NOW
    assert first_fail.failures == 1
    assert first_fail.retry_at == NOW + FOLLOWUP_SWEEP_SECONDS + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS
    assert first_fail.is_due(first_fail.retry_at - 1) is False
    assert first_fail.is_due(first_fail.retry_at) is True

    second_fail = first_fail.on_incomplete(first_fail.retry_at)
    assert second_fail.failures == 2
    assert second_fail.retry_at == first_fail.retry_at + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS * 2

    recovered = second_fail.on_complete(second_fail.retry_at)
    assert recovered == FollowupSweepSchedule(
        last_completed_at=second_fail.retry_at, retry_at=None, failures=0
    )

    title, issue_body, _ = _followup_payload(pr=42, round_number=4, comment_id="1001")
    group = FollowupFilingGroup(
        repo=REPO,
        issue_number=300,
        ticket_ids=("42",),
        comment_ids=("1001",),
        titles=(title,),
        additions=(("1001", None),),
    )
    issue = _snapshot(
        number=300,
        title=title,
        body=issue_body,
        author="shared-ops",
        author_type="User",
    )
    assert has_followup_provenance(group, issue) is True
    assert has_followup_provenance(group, _snapshot(number=300, title=title, body=issue_body, is_pull_request=True)) is False
    assert has_followup_provenance(group, _snapshot(number=300, title="Other", body=issue_body)) is False
    assert has_followup_provenance(group, _snapshot(number=300, title=title, body="no marker")) is False
    assert has_followup_provenance(group, _snapshot(repo=OTHER_REPO, number=300, title=title, body=issue_body)) is False

    own_auto_close = FollowupIssueComment(
        "10", "shared-ops", "User", body.replace("\n", "\r\n"), NOW
    )
    factory_login_auto_close = FollowupIssueComment("11", "factory-ops", "User", body, NOW)
    bot_auto_close = FollowupIssueComment("12", "factory[bot]", "Bot", body, NOW)
    spoofed_auto_close = FollowupIssueComment("13", "alice", "User", body, NOW)
    shared_human_note = FollowupIssueComment("14", "shared-ops", "User", "Please keep open.", NOW)
    edited_auto_close = FollowupIssueComment("15", "shared-ops", "User", body + "\nextra", NOW)

    assert is_auto_close_comment(own_auto_close, group, issue) is True
    assert is_auto_close_comment(factory_login_auto_close, group, issue, factory_logins=("factory-ops",)) is True
    assert is_auto_close_comment(bot_auto_close, group, issue) is True
    assert is_auto_close_comment(spoofed_auto_close, group, issue) is False
    assert is_auto_close_comment(shared_human_note, group, issue) is False
    assert is_auto_close_comment(edited_auto_close, group, issue) is False

    assert is_machine_followup_comment(own_auto_close, group, issue) is True
    assert is_machine_followup_comment(factory_login_auto_close, group, issue, factory_logins=("factory-ops",)) is True
    assert is_machine_followup_comment(shared_human_note, group, issue) is False
    assert is_machine_followup_comment(spoofed_auto_close, group, issue) is False

    outcome = FollowupCloseOutcome(REPO, 300, "closed", 2)
    result = FollowupSweepResult(ran=True, closed=(outcome,))
    assert result.ran is True
    assert result.complete is True
    assert result.closed == (outcome,)


def test_schema_migrates_followup_filings_check_preserving_rows_and_eval_counts(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy.db"
    title_1, body_1, _ = _followup_payload(pr=42, round_number=4, comment_id="1001")
    title_2, body_2, addition_2 = _followup_payload(pr=42, round_number=5, comment_id="1002")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE followup_filings (
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                comment_id TEXT NOT NULL,
                round INTEGER NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                labels TEXT NOT NULL,
                status TEXT NOT NULL
                    CHECK (status IN ('pending', 'filed', 'commented')),
                issue_number INTEGER,
                created_at REAL NOT NULL,
                addition TEXT,
                PRIMARY KEY (repo, ticket_id, comment_id)
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO followup_filings (
                repo, ticket_id, comment_id, round, title, body, labels,
                status, issue_number, created_at, addition
            ) VALUES (?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?)
            """,
            [
                (REPO, "42", "1001", 4, title_1, body_1, "commented", 300, STALE_AT, None),
                (REPO, "42", "1002", 5, title_2, body_2, "commented", 300, STALE_AT + 10, addition_2),
                (REPO, "43", "1003", 4, title_1, body_1, "filed", 301, STALE_AT + 20, None),
                (REPO, "44", "1004", 4, title_1, body_1, "pending", None, STALE_AT + 30, None),
            ],
        )
        conn.commit()

    def connect() -> sqlite3.Connection:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        return conn

    SQLiteJobQueue(db_path, clock=lambda: NOW)
    StateSchema(state_path=db_path, connect=connect).initialize()

    with connect() as conn:
        rows = [
            tuple(row)
            for row in conn.execute(
                """
                SELECT repo, ticket_id, comment_id, round, title, body, labels,
                       status, issue_number, created_at, addition
                FROM followup_filings
                ORDER BY ticket_id, comment_id
                """
            ).fetchall()
        ]
        assert rows == [
            (REPO, "42", "1001", 4, title_1, body_1, "[]", "commented", 300, STALE_AT, None),
            (REPO, "42", "1002", 5, title_2, body_2, "[]", "commented", 300, STALE_AT + 10, addition_2),
            (REPO, "43", "1003", 4, title_1, body_1, "[]", "filed", 301, STALE_AT + 20, None),
            (REPO, "44", "1004", 4, title_1, body_1, "[]", "pending", None, STALE_AT + 30, None),
        ]
        conn.execute(
            "UPDATE followup_filings SET status = 'auto_closed' WHERE repo = ? AND issue_number = 300",
            (REPO,),
        )
        conn.execute(
            """
            INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source)
            VALUES (?, '42', 'approved', 'merged', ?, 'ship')
            """,
            (REPO, NOW - 100),
        )
        conn.execute(
            """
            INSERT INTO followup_sweep_state (id, last_completed_at, retry_at, failures)
            VALUES (1, ?, NULL, 0)
            """,
            (NOW,),
        )
        conn.commit()

    metrics = build_metrics(db_path)
    assert metrics.followups == (
        (REPO, "42", f"https://github.com/{REPO}/issues/300"),
    )

    pre_addition_db = tmp_path / "pre_addition.db"
    with sqlite3.connect(pre_addition_db) as conn:
        conn.execute(
            """
            CREATE TABLE followup_filings (
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                comment_id TEXT NOT NULL,
                round INTEGER NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                labels TEXT NOT NULL,
                status TEXT NOT NULL
                    CHECK (status IN ('pending', 'filed', 'commented')),
                issue_number INTEGER,
                created_at REAL NOT NULL,
                PRIMARY KEY (repo, ticket_id, comment_id)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO followup_filings (
                repo, ticket_id, comment_id, round, title, body, labels,
                status, issue_number, created_at
            ) VALUES (?, '42', '1001', 4, ?, ?, '[]', 'commented', 300, ?)
            """,
            (REPO, title_1, body_1, STALE_AT),
        )
        conn.commit()

    def connect_pre() -> sqlite3.Connection:
        conn = sqlite3.connect(pre_addition_db)
        conn.row_factory = sqlite3.Row
        return conn

    SQLiteJobQueue(pre_addition_db, clock=lambda: NOW)
    StateSchema(state_path=pre_addition_db, connect=connect_pre).initialize()
    with connect_pre() as conn:
        conn.execute(
            "UPDATE followup_filings SET status = 'auto_closed' WHERE repo = ? AND issue_number = 300",
            (REPO,),
        )
        row = conn.execute(
            "SELECT status, addition FROM followup_filings WHERE repo = ? AND comment_id = '1001'",
            (REPO,),
        ).fetchone()
        assert (row["status"], row["addition"]) == ("auto_closed", None)


class _RecordingPort(_StubPort):
    def __init__(
        self,
        projects: Sequence[Project] = (),
        actions: object | None = None,
    ) -> None:
        super().__init__(projects)
        self._actions = actions
        self.exceptions: list[tuple[str, str, str, str]] = []
        self.wakes: list[tuple[str, str, str]] = []

    def _review_actions(self, ticket: object) -> object:
        if self._actions is None:
            raise AssertionError("no review actions configured")
        return self._actions

    def record_poll_exception(
        self, repo: str, ticket_id: str, exc: BaseException, *, prefix: str = ""
    ) -> None:
        self.exceptions.append((repo, ticket_id, prefix, type(exc).__name__))

    def wake_grok_once(
        self,
        ticket: TrackedTicket,
        *,
        reason: str,
        source_comment_id: str,
        detail: str,
        head: str | None = None,
        once_key: str | None = None,
    ) -> None:
        del detail, head, once_key
        self.wakes.append((ticket.repo, ticket.ticket_id, f"{reason}:{source_comment_id}"))


class _FakeFollowupClient(_FakeReader):
    def __init__(
        self,
        *,
        issues: dict[tuple[str, int], FollowupIssueSnapshot | BaseException] | None = None,
        comments: dict[tuple[str, int], Sequence[FollowupIssueComment] | BaseException] | None = None,
        open_tickets: dict[str, Sequence[OpenTicketRef] | BaseException] | None = None,
        writer_login: str = "factory-bot",
        writer_type: str | None = "User",
    ) -> None:
        super().__init__(issues=issues, comments=comments, open_tickets=open_tickets)
        self.writer_login = writer_login
        self.writer_type = writer_type
        self.issue_reads: list[tuple[str, int]] = []
        self.posted_comments: list[tuple[str, int, str, str]] = []
        self.closed_issues: list[tuple[str, int, str | None, bool]] = []
        self.comment_errors: dict[tuple[str, int], BaseException] = {}
        self.close_errors: dict[tuple[str, int], BaseException] = {}
        self.on_issue_read: dict[tuple[str, int], list[object]] = {}
        self._next_comment_id = 9000

    def read_followup_issue(self, repo: str, number: int) -> FollowupIssueSnapshot:
        key = (repo.lower(), number)
        self.issue_reads.append(key)
        callbacks = self.on_issue_read.get(key)
        if callbacks:
            hook = callbacks.pop(0)
            if callable(hook):
                hook()
        return super().read_followup_issue(repo, number)

    def post_issue_comment_once(self, repo: str, number: int, body: str, marker: str) -> str:
        key = (repo.lower(), number)
        err = self.comment_errors.pop(key, None)
        if err is not None:
            raise err
        existing = list(self.comments.get(key, ()))
        for item in existing:
            if marker in item.body.splitlines() and item.author == self.writer_login:
                return item.id
        self._next_comment_id += 1
        comment_id = str(self._next_comment_id)
        existing.append(
            FollowupIssueComment(
                id=comment_id,
                author=self.writer_login,
                author_type=self.writer_type,
                body=body,
                created_at=NOW,
            )
        )
        self.comments[key] = tuple(existing)
        snap = self.issues.get(key)
        if isinstance(snap, FollowupIssueSnapshot) and snap.comment_count is not None:
            self.issues[key] = FollowupIssueSnapshot(
                repo=snap.repo,
                number=snap.number,
                state=snap.state,
                is_pull_request=snap.is_pull_request,
                title=snap.title,
                body=snap.body,
                labels=snap.labels,
                created_at=snap.created_at,
                author=snap.author,
                author_type=snap.author_type,
                comment_count=len(existing),
                closed_by=snap.closed_by,
                closed_by_type=snap.closed_by_type,
            )
        self.posted_comments.append((repo.lower(), number, body, marker))
        return comment_id

    def close_issue(
        self,
        repo: str,
        number: int,
        comment: str | None,
        *,
        completed: bool = False,
        body: str | None = None,
    ) -> None:
        key = (repo.lower(), number)
        err = self.close_errors.pop(key, None)
        if err is not None:
            raise err
        self.closed_issues.append((repo.lower(), number, comment, completed))
        snap = self.issues.get(key)
        if isinstance(snap, FollowupIssueSnapshot):
            self.issues[key] = FollowupIssueSnapshot(
                repo=snap.repo,
                number=snap.number,
                state="closed",
                is_pull_request=snap.is_pull_request,
                title=snap.title,
                body=snap.body if body is None else body,
                labels=snap.labels,
                created_at=snap.created_at,
                author=snap.author,
                author_type=snap.author_type,
                comment_count=snap.comment_count,
                closed_by=self.writer_login,
                closed_by_type=self.writer_type,
            )


def _make_sweep_followups(
    tmp_path: Path,
    *,
    now: float = NOW,
    projects: Sequence[Project] = (),
    actions: object | None = None,
) -> tuple[Followups, Path, _RecordingPort]:
    db_path = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db_path, clock=lambda: now)

    def connect() -> sqlite3.Connection:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        return conn

    StateSchema(state_path=db_path, connect=connect).initialize()
    port = _RecordingPort(projects, actions=actions)
    return Followups(queue=queue, connect=connect, port=port), db_path, port


def _filing_statuses(db_path: Path) -> list[tuple[str, str, int | None, str]]:
    with sqlite3.connect(db_path) as conn:
        return [
            (str(r[0]), str(r[1]), r[2], str(r[3]))
            for r in conn.execute(
                """
                SELECT ticket_id, comment_id, issue_number, status
                FROM followup_filings
                ORDER BY ticket_id, comment_id
                """
            ).fetchall()
        ]


def test_sweep_closes_eligible_multi_verdict_issue_once_and_leaves_neighbour_untouched(
    tmp_path: Path,
) -> None:
    followups, db_path, _port = _make_sweep_followups(tmp_path, now=NOW)
    title_1, body_1, _ = _followup_payload(pr=42, round_number=4, comment_id="1001")
    title_2, body_2, addition_2 = _followup_payload(pr=42, round_number=5, comment_id="1002")
    _insert_filing(
        db_path, ticket_id="42", comment_id="1001", round_number=4, title=title_1, body=body_1, issue_number=300
    )
    _insert_filing(
        db_path,
        ticket_id="42",
        comment_id="1002",
        round_number=5,
        title=title_2,
        body=body_2,
        issue_number=300,
        addition=addition_2,
    )
    title_young, body_young = _insert_filing(
        db_path, ticket_id="43", comment_id="1003", issue_number=301
    )
    client = _FakeFollowupClient(
        issues={
            (REPO, 300): _snapshot(number=300, title=title_1, body=body_1, created_at=STALE_AT),
            (REPO, 301): _snapshot(number=301, title=title_young, body=body_young, created_at=STALE_AT + 1),
        },
        comments={
            (REPO, 300): (
                FollowupIssueComment("50", "factory-bot", "User", addition_2, STALE_AT + 10),
            )
        },
    )
    assert isinstance(client, FollowupWriteClient)

    result = followups.sweep(client, client, now=NOW)

    assert result.ran is True
    assert result.complete is True
    assert result.closed == (FollowupCloseOutcome(REPO, 300, "closed", 2),)
    assert result.reconciled == ()
    assert [(d.group.issue_number, d.reason) for d in result.preserved] == [(301, "too-young")]
    assert len(client.posted_comments) == 1
    repo, num, body, marker = client.posted_comments[0]
    assert (repo, num) == (REPO, 300)
    assert body == auto_close_comment(REPO, 300)
    assert marker == auto_close_marker(REPO, 300)
    assert client.closed_issues == [(REPO, 300, None, False)]
    assert _filing_statuses(db_path) == [
        ("42", "1001", 300, "auto_closed"),
        ("42", "1002", 300, "auto_closed"),
        ("43", "1003", 301, "commented"),
    ]

    rerun = followups.sweep(client, client, now=NOW)
    assert rerun.complete is True
    assert rerun.closed == ()
    assert len(client.posted_comments) == 1
    assert len(client.closed_issues) == 1


def test_sweep_refreshes_guards_immediately_before_writing(tmp_path: Path) -> None:
    followups, db_path, _port = _make_sweep_followups(tmp_path, now=NOW)
    title_lbl, body_lbl = _insert_filing(db_path, ticket_id="41", comment_id="411", issue_number=300)
    title_cmt, body_cmt = _insert_filing(db_path, ticket_id="42", comment_id="421", issue_number=301)
    title_db, body_db = _insert_filing(db_path, ticket_id="43", comment_id="431", issue_number=302)
    client = _FakeFollowupClient(
        issues={
            (REPO, 300): _snapshot(number=300, title=title_lbl, body=body_lbl, created_at=STALE_AT),
            (REPO, 301): _snapshot(number=301, title=title_cmt, body=body_cmt, created_at=STALE_AT),
            (REPO, 302): _snapshot(number=302, title=title_db, body=body_db, created_at=STALE_AT),
        }
    )

    def add_ready_label() -> None:
        client.issues[(REPO, 300)] = _snapshot(
            number=300, title=title_lbl, body=body_lbl, labels=("factory:ready",), created_at=STALE_AT
        )

    def add_human_comment() -> None:
        client.comments[(REPO, 301)] = (
            FollowupIssueComment("77", "alice", "User", "Wait, keeping this.", NOW - 5),
        )

    def add_pending_filing() -> None:
        _insert_filing(
            db_path,
            ticket_id="43",
            comment_id="432",
            round_number=5,
            status="pending",
            issue_number=None,
        )

    client.on_issue_read[(REPO, 300)] = [None, add_ready_label]
    client.on_issue_read[(REPO, 301)] = [None, add_human_comment]
    client.on_issue_read[(REPO, 302)] = [None, add_pending_filing]

    result = followups.sweep(client, client, now=NOW)

    assert client.posted_comments == []
    assert client.closed_issues == []
    assert result.closed == ()
    assert {d.group.issue_number: d.reason for d in result.preserved} == {
        300: "promotion-label",
        301: "human-comment",
    }
    assert [(d.issue_number, d.reason) for d in result.deferred] == [(302, "unfinished-filing")]
    assert result.complete is False
    assert _filing_statuses(db_path) == [
        ("41", "411", 300, "commented"),
        ("42", "421", 301, "commented"),
        ("43", "431", 302, "commented"),
        ("43", "432", None, "pending"),
    ]


def test_sweep_crash_recovery_after_comment_and_after_close_including_github_actions(
    tmp_path: Path,
) -> None:
    followups, db_path, _port = _make_sweep_followups(tmp_path, now=NOW)
    title_1, body_1, _ = _followup_payload(pr=42, round_number=4, comment_id="1001")
    title_2, body_2, addition_2 = _followup_payload(pr=42, round_number=5, comment_id="1002")
    _insert_filing(db_path, ticket_id="42", comment_id="1001", title=title_1, body=body_1, issue_number=300)
    _insert_filing(
        db_path,
        ticket_id="42",
        comment_id="1002",
        round_number=5,
        title=title_2,
        body=body_2,
        issue_number=300,
        addition=addition_2,
    )
    client = _FakeFollowupClient(
        issues={
            (REPO, 300): _snapshot(
                number=300, title=title_1, body=body_1, author="shared-ops", author_type="User"
            )
        },
        writer_login="shared-ops",
        writer_type="User",
    )
    client.close_errors[(REPO, 300)] = SystemExit("crash after comment before close")

    with pytest.raises(SystemExit, match="crash after comment"):
        followups.sweep(client, client, now=NOW)

    assert len(client.posted_comments) == 1
    assert client.closed_issues == []
    assert _filing_statuses(db_path) == [
        ("42", "1001", 300, "commented"),
        ("42", "1002", 300, "commented"),
    ]

    recovered = followups.sweep(client, client, now=NOW + 60)
    assert recovered.complete is True
    assert recovered.closed == (FollowupCloseOutcome(REPO, 300, "closed", 2),)
    assert len(client.posted_comments) == 1
    assert client.closed_issues == [(REPO, 300, None, False)]
    assert _filing_statuses(db_path) == [
        ("42", "1001", 300, "auto_closed"),
        ("42", "1002", 300, "auto_closed"),
    ]

    human_dir = tmp_path / "shared-human"
    human_dir.mkdir()
    human_followups, human_db, _ = _make_sweep_followups(human_dir, now=NOW)
    h_title, h_body = _insert_filing(human_db, ticket_id="44", comment_id="441", issue_number=301)
    human_client = _FakeFollowupClient(
        issues={
            (REPO, 301): _snapshot(
                number=301, title=h_title, body=h_body, author="shared-ops", author_type="User"
            )
        },
        writer_login="shared-ops",
        writer_type="User",
    )
    human_client.close_errors[(REPO, 301)] = SystemExit("crash before close")
    with pytest.raises(SystemExit):
        human_followups.sweep(human_client, human_client, now=NOW)

    human_client.comments[(REPO, 301)] = (
        *human_client.comments[(REPO, 301)],
        FollowupIssueComment("9999", "shared-ops", "User", "Actually keep this open.", NOW + 30),
    )
    human_retry = human_followups.sweep(human_client, human_client, now=NOW + 60)
    assert human_retry.complete is True
    assert human_retry.closed == ()
    assert [(d.group.issue_number, d.reason) for d in human_retry.preserved] == [
        (301, "human-comment")
    ]
    assert human_client.closed_issues == []
    assert _filing_statuses(human_db) == [("44", "441", 301, "commented")]

    reconcile_dir = tmp_path / "reconcile"
    reconcile_dir.mkdir()
    rec_followups, rec_db, _ = _make_sweep_followups(reconcile_dir, now=NOW)
    r_title, r_body = _insert_filing(rec_db, ticket_id="45", comment_id="451", issue_number=302)
    _insert_filing(rec_db, ticket_id="45", comment_id="452", round_number=5, title=r_title, body=r_body, issue_number=302)
    rec_client = _FakeFollowupClient(
        issues={
            (REPO, 302): _snapshot(
                number=302,
                state="open",
                title=r_title,
                body=r_body,
                author="shared-ops",
                author_type="User",
            )
        },
        writer_login="shared-ops",
        writer_type="User",
    )
    rec_client.close_errors[(REPO, 302)] = SystemExit("crash after remote close before local DB update")
    with pytest.raises(SystemExit, match="crash after remote close"):
        rec_followups.sweep(rec_client, rec_client, now=NOW)
    assert len(rec_client.posted_comments) == 1
    rec_notice_id = rec_client.comments[(REPO, 302)][0].id
    rec_client.issues[(REPO, 302)] = _snapshot(
        number=302,
        state="closed",
        title=r_title,
        body=with_auto_close_body_marker(r_body, REPO, 302, rec_notice_id),
        author="shared-ops",
        author_type="User",
        closed_by="shared-ops",
        closed_by_type="User",
    )
    rec_client.open_tickets = {REPO: ()}
    rec_result = rec_followups.sweep(rec_client, rec_client, now=NOW + 60)
    assert rec_result.complete is True
    assert rec_result.closed == ()
    assert rec_result.reconciled == (FollowupCloseOutcome(REPO, 302, "reconciled", 2),)
    assert len(rec_client.posted_comments) == 1
    assert rec_client.closed_issues == []
    assert _filing_statuses(rec_db) == [
        ("45", "451", 302, "auto_closed"),
        ("45", "452", 302, "auto_closed"),
    ]

    gh_dir = tmp_path / "gh-crash"
    gh_dir.mkdir()
    gh_followups, gh_db, _ = _make_sweep_followups(gh_dir, now=NOW)
    g_title, g_body = _insert_filing(gh_db, ticket_id="46", comment_id="461", issue_number=303)
    state = {"closed": False, "comments": [], "crash_on_close": True, "posts": 0, "patches": 0}

    def scripted_gh(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        rest = tuple(argv[len(GH) :])
        assert rest[0] == "api"
        args = rest[1:]
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "shared-ops"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            open_list = [] if state["closed"] else [{"number": 303, "body": g_body}]
            return GhResult(0, json.dumps(open_list), "")
        if args == (f"repos/{REPO}/issues/303",):
            return GhResult(
                0,
                json.dumps(
                    _issue_json(
                        number=303,
                        state="closed" if state["closed"] else "open",
                        title=g_title,
                        body=g_body,
                        author="shared-ops",
                        author_type="User",
                        comments=len(state["comments"]),
                    )
                ),
                "",
            )
        if args == ("--paginate", f"repos/{REPO}/issues/303/comments?per_page=100"):
            return GhResult(0, json.dumps(state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/303/comments"):
            state["posts"] += 1
            posted_body = args[4].removeprefix("body=")
            cid = 700 + state["posts"]
            state["comments"].append(
                {
                    "id": cid,
                    "user": {"login": "shared-ops", "type": "User"},
                    "body": posted_body,
                    "created_at": _iso(NOW),
                }
            )
            return GhResult(0, json.dumps({"id": cid}), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/303"):
            if state["crash_on_close"]:
                state["crash_on_close"] = False
                raise SystemExit("simulated crash before close")
            state["patches"] += 1
            state["closed"] = True
            return GhResult(0, json.dumps({"state": "closed"}), "")
        raise AssertionError(f"unexpected gh call: {args}")

    actions = GitHubReviewActions(runner=scripted_gh)
    assert isinstance(actions, FollowupWriteClient)
    with pytest.raises(SystemExit, match="simulated crash before close"):
        gh_followups.sweep(actions, actions, now=NOW)
    assert state["posts"] == 1
    assert state["patches"] == 0

    gh_retry = gh_followups.sweep(actions, actions, now=NOW + 30)
    assert gh_retry.complete is True
    assert gh_retry.closed == (FollowupCloseOutcome(REPO, 303, "closed", 1),)
    assert state["posts"] == 1
    assert state["patches"] == 1
    assert _filing_statuses(gh_db) == [("46", "461", 303, "auto_closed")]


def test_sweep_leaves_manually_closed_issues_alone_with_zero_writes(tmp_path: Path) -> None:
    followups, db_path, _port = _make_sweep_followups(tmp_path, now=NOW)
    title_0, body_0 = _insert_filing(db_path, ticket_id="51", comment_id="511", issue_number=310)
    title_1, body_1 = _insert_filing(db_path, ticket_id="52", comment_id="521", issue_number=311)
    client = _FakeFollowupClient(
        issues={
            (REPO, 310): FollowupIssueSnapshot(
                repo=REPO,
                number=310,
                state="closed",
                is_pull_request=False,
                title=title_0,
                body=body_0,
                labels=(),
                created_at=STALE_AT,
                author="factory-bot",
                author_type="User",
                comment_count=0,
            ),
            (REPO, 311): FollowupIssueSnapshot(
                repo=REPO,
                number=311,
                state="closed",
                is_pull_request=False,
                title=title_1,
                body=body_1,
                labels=(),
                created_at=STALE_AT,
                author="factory-bot",
                author_type="User",
                comment_count=2,
            ),
        },
        comments={
            (REPO, 311): (
                FollowupIssueComment("1", "alice", "User", "Fixed elsewhere.", STALE_AT + 10),
                FollowupIssueComment("2", "alice", "User", auto_close_comment(REPO, 311), STALE_AT + 20),
            )
        },
    )

    result = followups.sweep(client, client, now=NOW)

    assert result.complete is True
    assert result.closed == ()
    assert result.reconciled == ()
    assert {d.group.issue_number: d.reason for d in result.preserved} == {
        310: "closed",
        311: "closed",
    }
    assert (REPO, 310) not in client.comment_reads
    assert client.posted_comments == []
    assert client.closed_issues == []
    assert _filing_statuses(db_path) == [
        ("51", "511", 310, "commented"),
        ("52", "521", 311, "commented"),
    ]


def test_reopened_with_factory_ready_stays_open_and_auto_closed_issue_is_not_reused(
    tmp_path: Path,
) -> None:
    class _ParkActions:
        def __init__(self) -> None:
            self.filed: list[tuple[str, str]] = []
            self.additions: list[tuple[int, str]] = []
            self.links: list[tuple[str, str]] = []

        def open_issue_labels(self, ticket: TrackedTicket, number: int) -> tuple[str, ...] | None:
            del ticket, number
            return ()

        def file_issue(
            self,
            ticket: TrackedTicket,
            title: str,
            body: str,
            labels: tuple[str, ...],
            marker: str,
            since: float,
        ) -> int:
            del ticket, labels, marker, since
            self.filed.append((title, body))
            return 350

        def comment_on_issue_once(
            self, ticket: TrackedTicket, number: int, body: str, marker: str
        ) -> None:
            del ticket, marker
            self.additions.append((number, body))

        def comment_once(self, ticket: TrackedTicket, body: str, marker: str) -> None:
            del ticket
            self.links.append((body, marker))

    park_actions = _ParkActions()
    followups, db_path, _port = _make_sweep_followups(tmp_path, now=NOW, actions=park_actions)
    title_1, body_1 = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client = _FakeFollowupClient(
        issues={(REPO, 300): _snapshot(number=300, title=title_1, body=body_1, created_at=STALE_AT)}
    )

    first = followups.sweep(client, client, now=NOW)
    assert first.closed == (FollowupCloseOutcome(REPO, 300, "closed", 1),)

    client.issues[(REPO, 300)] = _snapshot(
        number=300,
        state="open",
        title=title_1,
        body=body_1,
        labels=("factory:ready",),
        created_at=STALE_AT,
    )
    after_reopen = followups.sweep(client, client, now=NOW + FOLLOWUP_SWEEP_SECONDS)
    assert after_reopen.complete is True
    assert after_reopen.closed == ()
    assert len(client.closed_issues) == 1

    title_commented, body_commented = _insert_filing(
        db_path, ticket_id="49", comment_id="4901", issue_number=349
    )
    client.issues[(REPO, 349)] = _snapshot(
        number=349,
        state="open",
        title=title_commented,
        body=body_commented,
        labels=("factory:ready",),
        created_at=STALE_AT,
    )
    reopened_commented = followups.sweep(client, client, now=NOW + FOLLOWUP_SWEEP_SECONDS)
    assert reopened_commented.complete is True
    assert reopened_commented.closed == ()
    assert [(d.group.issue_number, d.reason) for d in reopened_commented.preserved] == [
        (349, "promotion-label")
    ]
    assert len(client.closed_issues) == 1

    factory = FactoryConfig(
        base_branch="main",
        tickets="github",
        builder_harness="claude",
        reviewer_harness="codex",
        rounds_low=1,
        rounds_high=3,
        verify="none",
        ship="merge",
        skills=(),
        followup_from_round=4,
    )
    pr_ticket = TrackedTicket(
        repo=REPO,
        ticket_id="42",
        factory=factory,
        comments=(),
        current_head="a" * 40,
        ci={},
        risk="low",
        pr_number="42",
        intake_label="factory:ready",
    )
    verdict_comment = Comment(
        id="1002",
        author="codex-login",
        body=(
            "<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round=5/5 head=aaaaaaa verdict=APPROVE risk=low -->\n"
            "1. [follow-up] lib/x.py:5 new follow-up finding.\n"
        ),
        created_at=NOW + 100,
        url=f"https://github.com/{REPO}/pull/42#issuecomment-1002",
    )
    with followups.connect() as conn:
        followups.record(conn, pr_ticket, verdict_comment, round_number=5)
        conn.commit()
    followups.park(pr_ticket)

    assert len(park_actions.filed) == 1
    assert park_actions.additions == []
    assert _filing_statuses(db_path) == [
        ("42", "1001", 300, "auto_closed"),
        ("42", "1002", 350, "commented"),
        ("49", "4901", 349, "commented"),
    ]


def test_sweep_if_due_persists_weekly_cadence_and_retry_backoff_on_failures(
    tmp_path: Path,
) -> None:
    followups, db_path, port = _make_sweep_followups(tmp_path, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client = _FakeFollowupClient(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body, created_at=STALE_AT)},
        open_tickets={REPO: RuntimeError("gh timeout")},
    )

    fail_1 = followups.sweep_if_due(client, client, now=NOW)
    assert fail_1.ran is True
    assert fail_1.complete is False
    assert fail_1.dependency_error is not None
    assert client.posted_comments == []
    assert client.closed_issues == []
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]
    sched_1 = followups.sweep_schedule()
    assert sched_1 == FollowupSweepSchedule(
        last_completed_at=None,
        retry_at=NOW + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS,
        failures=1,
    )

    reads_before = len(client.open_ticket_reads)
    skipped = followups.sweep_if_due(client, client, now=NOW + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS - 1)
    assert skipped.ran is False
    assert len(client.open_ticket_reads) == reads_before

    client.open_tickets = None
    client.close_errors[(REPO, 300)] = RuntimeError("502 Bad Gateway")
    t_retry_1 = NOW + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS
    fail_2 = followups.sweep_if_due(client, client, now=t_retry_1)
    assert fail_2.ran is True
    assert fail_2.complete is False
    assert [(d.issue_number, d.reason) for d in fail_2.deferred] == [(300, "write-error")]
    assert port.exceptions == [(REPO, "300", "followup-sweep: ", "RuntimeError")]
    sched_2 = followups.sweep_schedule()
    assert sched_2 == FollowupSweepSchedule(
        last_completed_at=None,
        retry_at=t_retry_1 + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS * 2,
        failures=2,
    )

    t_retry_2 = t_retry_1 + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS * 2
    ok = followups.sweep_if_due(client, client, now=t_retry_2)
    assert ok.ran is True
    assert ok.complete is True
    assert ok.closed == (FollowupCloseOutcome(REPO, 300, "closed", 1),)
    assert followups.sweep_schedule() == FollowupSweepSchedule(
        last_completed_at=t_retry_2, retry_at=None, failures=0
    )

    reads_after_ok = len(client.open_ticket_reads)
    not_due = followups.sweep_if_due(client, client, now=t_retry_2 + FOLLOWUP_SWEEP_SECONDS - 1)
    assert not_due.ran is False
    assert len(client.open_ticket_reads) == reads_after_ok

    next_week = followups.sweep_if_due(client, client, now=t_retry_2 + FOLLOWUP_SWEEP_SECONDS)
    assert next_week.ran is True
    assert next_week.complete is True
    assert followups.sweep_schedule() == FollowupSweepSchedule(
        last_completed_at=t_retry_2 + FOLLOWUP_SWEEP_SECONDS, retry_at=None, failures=0
    )


class _EmptyPollSource:
    def __init__(self, github: object | None = None) -> None:
        self.github = github

    def github_candidates(
        self, label_prefix: str, *, exclude: object = frozenset()
    ) -> tuple[TrackedTicket, ...]:
        del label_prefix, exclude
        return ()

    def linear_candidates(
        self, query: str, *, exclude: object = frozenset(), reserve: int = 0
    ) -> tuple[TrackedTicket, ...]:
        del query, exclude, reserve
        return ()

    def tracked_tickets(self, refs: object) -> tuple[TrackedTicket, ...]:
        del refs
        return ()


class _NoopGrok:
    def deliver(self, *args: object, **kwargs: object) -> None:
        del args, kwargs


def _make_dispatcher(
    db_path: Path,
    *,
    clock: object,
    review_actions: object,
    projects: Sequence[Project] = (),
    followup_reader: object | None = None,
    followup_writer: object | None = None,
    followup_open_tickets: object | None = None,
) -> Dispatcher:
    queue = SQLiteJobQueue(db_path, clock=clock)
    return Dispatcher(
        db_path,
        queue,
        trusted_logins={"github": {"factory-bot": {"grok-bot"}}},
        review_actions=review_actions,
        grok_delivery=_NoopGrok(),
        projects=projects,
        followup_reader=followup_reader,
        followup_writer=followup_writer,
        followup_open_tickets=followup_open_tickets,
    )


def test_dispatcher_weekly_sweep_runs_without_active_prs_enforces_all_guards_and_persists_cadence(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "orch.db"
    now = [NOW]
    projects = (
        Project(repo=REPO, intake=Intake(label="queue:ready")),
        Project(repo=OTHER_REPO),
    )
    titles_bodies: dict[int, tuple[str, str]] = {}
    gh_calls: list[tuple[str, ...]] = []
    posted: list[tuple[int, str]] = []
    comments_by_issue: dict[int, list[dict[str, object]]] = {}
    closed: list[int] = []
    closed_set: set[int] = set()

    def build_issues() -> dict[int, dict[str, object]]:
        return {
            300: _issue_json(
                number=300,
                state="closed" if 300 in closed_set else "open",
                title=titles_bodies[300][0],
                body=titles_bodies[300][1],
                created_at=STALE_AT,
                comments=len(comments_by_issue.get(300, ())),
                closed_by="factory-bot" if 300 in closed_set else None,
                closed_by_type="User" if 300 in closed_set else None,
            ),
            301: _issue_json(
                number=301,
                state="closed" if 301 in closed_set else "open",
                title=titles_bodies[301][0],
                body=titles_bodies[301][1],
                created_at=STALE_AT + 1,
                comments=len(comments_by_issue.get(301, ())),
                closed_by="factory-bot" if 301 in closed_set else None,
                closed_by_type="User" if 301 in closed_set else None,
            ),
            302: _issue_json(
                number=302,
                title=titles_bodies[302][0],
                body=titles_bodies[302][1],
                labels=("factory:ready",),
                created_at=STALE_AT,
            ),
            303: _issue_json(
                number=303,
                title=titles_bodies[303][0],
                body=titles_bodies[303][1],
                labels=("queue:ready",),
                created_at=STALE_AT,
            ),
            304: _issue_json(
                number=304,
                title=titles_bodies[304][0],
                body=titles_bodies[304][1],
                labels=("urgent",),
                created_at=STALE_AT,
            ),
            305: _issue_json(
                number=305,
                title=titles_bodies[305][0],
                body=titles_bodies[305][1],
                created_at=STALE_AT,
                comments=2,
            ),
            306: _issue_json(
                number=306,
                title=titles_bodies[306][0],
                body=titles_bodies[306][1],
                created_at=STALE_AT,
            ),
            307: _issue_json(
                number=307,
                title=titles_bodies[307][0],
                body=titles_bodies[307][1],
                created_at=STALE_AT,
            ),
            308: _issue_json(
                number=308,
                title=titles_bodies[308][0],
                body=titles_bodies[308][1],
                created_at=STALE_AT,
                is_pr=True,
            ),
            309: _issue_json(
                number=309,
                title="Manual follow-up note",
                body=titles_bodies[309][1],
                created_at=STALE_AT,
            ),
        }

    def runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        rest = tuple(argv[len(GH) :])
        assert rest[0] == "api"
        args = rest[1:]
        gh_calls.append(args)
        issues = build_issues()
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "factory-bot"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            page_1 = [
                {"number": num, "body": str(payload["body"])}
                for num, payload in sorted(issues.items())
                if payload["state"] == "open"
            ]
            page_2 = [{"number": 501, "body": "Unlabelled work.\nDepends on: #306"}]
            return GhResult(0, json.dumps(page_1) + "\n" + json.dumps(page_2), "")
        if args == ("--paginate", f"repos/{OTHER_REPO}/issues?state=open&per_page=100"):
            return GhResult(
                0, json.dumps([{"number": 700, "body": f"Depends on: {REPO}#307"}]), ""
            )
        if len(args) == 1 and args[0].startswith(f"repos/{REPO}/issues/"):
            num = int(args[0].rsplit("/", 1)[1])
            return GhResult(0, json.dumps(issues[num]), "")
        if args == ("--paginate", f"repos/{REPO}/issues/305/comments?per_page=100"):
            p1 = [
                {
                    "id": 10,
                    "user": {"login": "factory[bot]", "type": "Bot"},
                    "body": "Bot note",
                    "created_at": _iso(STALE_AT + 10),
                }
            ]
            p2 = [
                {
                    "id": 11,
                    "user": {"login": "alice", "type": "User"},
                    "body": "Human comment on page 2",
                    "created_at": _iso(STALE_AT + 20),
                }
            ]
            return GhResult(0, json.dumps(p1) + "\n" + json.dumps(p2), "")
        if len(args) == 2 and args[0] == "--paginate" and args[1].endswith("/comments?per_page=100"):
            num = int(args[1].split("/")[-2])
            return GhResult(0, json.dumps(comments_by_issue.get(num, [])), "")
        if args[:2] == ("-X", "POST") and args[2].endswith("/comments"):
            num = int(args[2].split("/")[-2])
            body = args[4].removeprefix("body=")
            posted.append((num, body))
            cid = 900 + len(posted)
            comments_by_issue.setdefault(num, []).append(
                {
                    "id": cid,
                    "user": {"login": "factory-bot", "type": "User"},
                    "body": body,
                    "created_at": _iso(now[0]),
                }
            )
            return GhResult(0, json.dumps({"id": cid}), "")
        if args[:2] == ("-X", "PATCH") and args[2].startswith(f"repos/{REPO}/issues/"):
            num = int(args[2].rsplit("/", 1)[1])
            closed.append(num)
            closed_set.add(num)
            return GhResult(0, json.dumps({"state": "closed"}), "")
        raise AssertionError(f"unexpected gh call: {args}")

    actions = GitHubReviewActions(runner=runner)
    dispatcher = _make_dispatcher(
        db_path,
        clock=lambda: now[0],
        review_actions={REPO: actions, OTHER_REPO: actions},
        projects=projects,
        followup_reader=actions,
    )
    for idx, issue_num in enumerate(range(300, 310), start=10):
        titles_bodies[issue_num] = _insert_filing(
            db_path,
            ticket_id=str(idx),
            comment_id=str(1000 + idx),
            issue_number=issue_num,
        )

    source = _EmptyPollSource()
    PollLoop(dispatcher, source).run(max_polls=1)

    assert closed == [300]
    assert [num for num, _ in posted] == [300]
    assert posted[0][1] == auto_close_comment(REPO, 300)
    statuses = {issue: status for _tid, _cid, issue, status in _filing_statuses(db_path)}
    assert statuses[300] == "auto_closed"
    for num in range(301, 310):
        assert statuses[num] == "commented"

    calls_after_first = len(gh_calls)
    now[0] = NOW + 60
    dispatcher.poll_once(source)
    assert len(gh_calls) == calls_after_first

    now[0] = NOW + FOLLOWUP_SWEEP_SECONDS - 1
    dispatcher.poll_once(source)
    assert len(gh_calls) == calls_after_first

    restarted = _make_dispatcher(
        db_path,
        clock=lambda: now[0],
        review_actions={REPO: actions, OTHER_REPO: actions},
        projects=projects,
        followup_reader=actions,
    )
    restarted.poll_once(source)
    assert len(gh_calls) == calls_after_first

    now[0] = NOW + FOLLOWUP_SWEEP_SECONDS
    restarted.poll_once(source)
    assert len(gh_calls) > calls_after_first
    assert closed == [300, 301]
    assert [num for num, _ in posted] == [300, 301]


def test_dispatcher_weekly_sweep_backoff_survives_restart_and_retries(tmp_path: Path) -> None:
    db_path = tmp_path / "orch.db"
    now = [NOW]
    client = _FakeFollowupClient(open_tickets={REPO: RuntimeError("transient outage")})
    dispatcher = _make_dispatcher(
        db_path,
        clock=lambda: now[0],
        review_actions=client,
        projects=(Project(repo=REPO),),
        followup_reader=client,
        followup_writer=client,
    )
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client.issues[(REPO, 300)] = _snapshot(number=300, title=title, body=body, created_at=STALE_AT)

    source = _EmptyPollSource()
    PollLoop(dispatcher, source).run(max_polls=1)
    assert client.posted_comments == []
    assert client.closed_issues == []
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]
    reads_after_fail = len(client.open_ticket_reads)

    now[0] = NOW + 60
    dispatcher.poll_once(source)
    assert len(client.open_ticket_reads) == reads_after_fail

    now[0] = NOW + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS - 1
    restarted = _make_dispatcher(
        db_path,
        clock=lambda: now[0],
        review_actions=client,
        projects=(Project(repo=REPO),),
        followup_reader=client,
        followup_writer=client,
    )
    restarted.poll_once(source)
    assert len(client.open_ticket_reads) == reads_after_fail

    client.open_tickets = None
    now[0] = NOW + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS
    restarted.poll_once(source)
    assert len(client.posted_comments) == 1
    assert client.closed_issues == [(REPO, 300, None, False)]
    assert _filing_statuses(db_path) == [("42", "1001", 300, "auto_closed")]
    assert restarted.followups.sweep_schedule() == FollowupSweepSchedule(
        last_completed_at=now[0], retry_at=None, failures=0
    )


def test_live_poll_source_open_linear_tickets_paginates_and_fails_closed(tmp_path: Path) -> None:
    orch_yml = tmp_path / "orch.yml"
    orch_yml.write_text(
        "poll_seconds: 60\n"
        "linear:\n"
        "  api_key_env: LINEAR_KEY\n"
        "trusted_logins:\n"
        "  factory-bot: [grok-bot]\n"
        "trusted_linear_users:\n"
        "  linear:user-1: [grok-bot]\n"
        "projects:\n"
        f"  - repo: {REPO}\n"
        f"  - repo: {OTHER_REPO}\n"
        "    linear_project_ids: [proj-1]\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(orch_yml)
    assert config is not None
    assert [f for f in findings if f.severity == "error"] == []

    requests_seen: list[dict[str, object]] = []

    def transport(url: str, headers: object, body: bytes, timeout: float) -> HTTPResult:
        del url, headers, timeout
        payload = json.loads(body.decode("utf-8"))
        requests_seen.append(payload)
        if "updatedSince" in payload["variables"]:
            return HTTPResult(
                200,
                json.dumps(
                    {
                        "data": {
                            "issues": {
                                "nodes": [],
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                            }
                        }
                    }
                ),
            )
        after = payload["variables"].get("after")
        if after is None:
            return HTTPResult(
                200,
                json.dumps(
                    {
                        "data": {
                            "issues": {
                                "nodes": [
                                    {
                                        "identifier": "ENG-1",
                                        "description": None,
                                        "project": {"id": "proj-1"},
                                    }
                                ],
                                "pageInfo": {"hasNextPage": True, "endCursor": "cursor-1"},
                            }
                        }
                    }
                ),
            )
        assert after == "cursor-1"
        return HTTPResult(
            200,
            json.dumps(
                {
                    "data": {
                        "issues": {
                            "nodes": [
                                {
                                    "identifier": "ENG-2",
                                    "description": f"Depends on: {REPO}#300",
                                    "project": {"id": "proj-1"},
                                }
                            ],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                }
            ),
        )

    source = LivePollSource(
        config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=transport,
    )
    try:
        tickets = source.open_linear_tickets()
    finally:
        source.close()

    assert len(requests_seen) == 3
    assert tickets == (
        OpenTicketRef(Ref("linear", OTHER_REPO, "ENG-1"), ""),
        OpenTicketRef(Ref("linear", OTHER_REPO, "ENG-2"), f"Depends on: {REPO}#300"),
    )

    followups, db_path, _port = _make_sweep_followups(tmp_path, now=NOW, projects=config.projects)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client = _FakeFollowupClient(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body),), OTHER_REPO: ()},
    )
    sweep_res = followups.sweep(client, client, now=NOW, extra_open_tickets=lambda: tickets)
    assert sweep_res.complete is True
    assert sweep_res.closed == ()
    assert [(d.group.issue_number, d.reason) for d in sweep_res.preserved] == [
        (300, "incoming-dependency")
    ]

    for bad_response in (
        HTTPResult(
            200,
            json.dumps(
                {
                    "data": {
                        "issues": {
                            "nodes": [
                                {
                                    "identifier": "ENG-1",
                                    "description": "",
                                    "project": {"id": "proj-1"},
                                }
                            ],
                            "pageInfo": {"hasNextPage": True, "endCursor": None},
                        }
                    }
                }
            ),
        ),
        HTTPResult(
            200,
            json.dumps(
                {
                    "data": {
                        "issues": {
                            "nodes": [
                                {
                                    "identifier": "ENG-1",
                                    "description": "",
                                    "project": {"id": "proj-1"},
                                },
                                {
                                    "identifier": "ENG-1",
                                    "description": "",
                                    "project": {"id": "proj-1"},
                                },
                            ],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                }
            ),
        ),
        HTTPResult(502, ""),
    ):
        bad_source = LivePollSource(
            config,
            environ={"LINEAR_KEY": "test-secret"},
            linear_transport=lambda _u, _h, _b, _t, resp=bad_response: resp,
        )
        try:
            with pytest.raises(PollSourceError):
                bad_source.open_linear_tickets()
        finally:
            bad_source.close()

    gh_only_yml = tmp_path / "gh_only.yml"
    gh_only_yml.write_text(
        "poll_seconds: 60\n"
        "driver: pull\n"
        "trusted_logins:\n"
        "  factory-bot: [grok-bot]\n"
        "projects:\n"
        f"  - repo: {REPO}\n",
        encoding="utf-8",
    )
    gh_config, gh_findings = load_orch_yml(gh_only_yml)
    assert gh_config is not None
    assert [f for f in gh_findings if f.severity == "error"] == []
    gh_source = LivePollSource(
        gh_config,
        linear_transport=lambda *_a: (_ for _ in ()).throw(AssertionError("unexpected linear call")),
    )
    try:
        assert gh_source.open_linear_tickets() == ()
    finally:
        gh_source.close()

    runtime_db = tmp_path / "runtime.db"
    rt_dispatcher, rt_source = poll_runtime(runtime_db, gh_only_yml, create=True)
    try:
        assert rt_dispatcher.followup_reader is rt_source.github
        assert rt_dispatcher.followup_open_tickets == rt_source.open_linear_tickets
        assert rt_source.linear_inventory_store is not None
    finally:
        rt_source.close()


def test_sweep_rechecks_eligibility_after_notice_post_before_closing_via_github_actions(
    tmp_path: Path,
) -> None:
    def run_race(case_name: str, mutate_on_post: object) -> tuple[FollowupSweepResult, dict[str, object], Path]:
        case_dir = tmp_path / case_name
        case_dir.mkdir()
        followups, db_path, _port = _make_sweep_followups(case_dir, now=NOW)
        title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
        state: dict[str, object] = {
            "state": "open",
            "labels": [],
            "comments": [],
            "closed_by": None,
            "posts": 0,
            "patches": 0,
        }

        def runner(argv: Sequence[str], timeout: float) -> GhResult:
            assert timeout > 0
            rest = tuple(argv[len(GH) :])
            assert rest[0] == "api"
            args = rest[1:]
            if args == ("user",):
                return GhResult(0, json.dumps({"login": "factory-bot"}), "")
            if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
                open_list = [] if state["state"] != "open" else [{"number": 300, "body": body}]
                return GhResult(0, json.dumps(open_list), "")
            if args == (f"repos/{REPO}/issues/300",):
                payload = _issue_json(
                    number=300,
                    state=str(state["state"]),
                    title=title,
                    body=body,
                    labels=tuple(state["labels"]),
                    created_at=STALE_AT,
                    author="factory-bot",
                    author_type="User",
                    comments=len(state["comments"]),
                )
                payload["closed_by"] = state["closed_by"]
                return GhResult(0, json.dumps(payload), "")
            if args == ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"):
                return GhResult(0, json.dumps(state["comments"]), "")
            if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/300/comments"):
                state["posts"] = int(state["posts"]) + 1
                posted_body = args[4].removeprefix("body=")
                cid = 900 + int(state["posts"])
                state["comments"].append(
                    {
                        "id": cid,
                        "user": {"login": "factory-bot", "type": "User"},
                        "body": posted_body,
                        "created_at": _iso(NOW),
                    }
                )
                assert callable(mutate_on_post)
                mutate_on_post(state)
                return GhResult(0, json.dumps({"id": cid}), "")
            if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/300"):
                state["patches"] = int(state["patches"]) + 1
                state["state"] = "closed"
                state["closed_by"] = {"login": "factory-bot", "type": "User"}
                return GhResult(0, json.dumps({"state": "closed"}), "")
            raise AssertionError(f"unexpected gh call: {args}")

        actions = GitHubReviewActions(runner=runner)
        result = followups.sweep(actions, actions, now=NOW)
        return result, state, db_path

    def add_ready(state: dict[str, object]) -> None:
        state["labels"].append("factory:ready")

    res_ready, state_ready, db_ready = run_race("race-ready", add_ready)
    assert res_ready.closed == ()
    assert res_ready.reconciled == ()
    assert [(d.group.issue_number, d.reason) for d in res_ready.preserved] == [(300, "promotion-label")]
    assert state_ready["state"] == "open"
    assert state_ready["patches"] == 0
    assert _filing_statuses(db_ready) == [("42", "1001", 300, "commented")]

    def add_human_comment(state: dict[str, object]) -> None:
        state["comments"].append(
            {
                "id": 999,
                "user": {"login": "alice", "type": "User"},
                "body": "Keeping this open for next sprint.",
                "created_at": _iso(NOW + 1),
            }
        )

    res_human, state_human, db_human = run_race("race-human", add_human_comment)
    assert res_human.closed == ()
    assert res_human.reconciled == ()
    assert [(d.group.issue_number, d.reason) for d in res_human.preserved] == [(300, "human-comment")]
    assert state_human["state"] == "open"
    assert state_human["patches"] == 0
    assert _filing_statuses(db_human) == [("42", "1001", 300, "commented")]

    def manual_close(state: dict[str, object]) -> None:
        state["state"] = "closed"
        state["closed_by"] = {"login": "alice", "type": "User"}

    res_closed, state_closed, db_closed = run_race("race-closed", manual_close)
    assert res_closed.closed == ()
    assert res_closed.reconciled == ()
    assert [(d.group.issue_number, d.reason) for d in res_closed.preserved] == [(300, "closed")]
    assert state_closed["patches"] == 0
    assert _filing_statuses(db_closed) == [("42", "1001", 300, "commented")]


def test_live_poll_source_open_linear_tickets_resumes_across_cycles_for_large_inventories(
    tmp_path: Path,
) -> None:
    def make_linear_config(case_dir: Path) -> object:
        orch_yml = case_dir / "orch.yml"
        orch_yml.write_text(
            "poll_seconds: 60\n"
            "linear:\n"
            "  api_key_env: LINEAR_KEY\n"
            "trusted_logins:\n"
            "  factory-bot: [grok-bot]\n"
            "trusted_linear_users:\n"
            "  linear:user-1: [grok-bot]\n"
            "projects:\n"
            f"  - repo: {REPO}\n"
            f"  - repo: {OTHER_REPO}\n"
            "    linear_project_ids: [proj-1]\n",
            encoding="utf-8",
        )
        config, findings = load_orch_yml(orch_yml)
        assert config is not None
        assert [f for f in findings if f.severity == "error"] == []
        return config

    def run_inventory_case(
        name: str,
        *,
        total_issues: int,
        last_description: str = "",
        ordinary_requests_per_cycle: int = 0,
    ) -> tuple[FollowupSweepResult, _FakeFollowupClient, list[str | None]]:
        case_dir = tmp_path / name
        case_dir.mkdir()
        config = make_linear_config(case_dir)
        now = [NOW]
        open_cursors_seen: list[str | None] = []
        delta_cursors_seen: list[str | None] = []
        ordinary_calls_this_cycle = [0]

        def transport(url: str, headers: object, body: bytes, timeout: float) -> HTTPResult:
            del url, headers, timeout
            payload = json.loads(body.decode("utf-8"))
            query = str(payload.get("query", ""))
            variables = payload.get("variables", {})
            if "FactoryPoll" in query:
                ordinary_calls_this_cycle[0] += 1
                after = variables.get("after")
                return HTTPResult(
                    200,
                    json.dumps(
                        {
                            "data": {
                                "searchIssues": {
                                    "nodes": [],
                                    "pageInfo": {
                                        "hasNextPage": after is None,
                                        "endCursor": "search-1" if after is None else None,
                                    },
                                }
                            }
                        }
                    ),
                )
            if "FactoryStates" in query:
                ordinary_calls_this_cycle[0] += 1
                return HTTPResult(200, json.dumps({"data": {"issues": {"nodes": []}}}))
            if "FactoryOpenIssuesUpdatedSince" in query:
                after = variables.get("after")
                delta_cursors_seen.append(after)
                return HTTPResult(
                    200,
                    json.dumps(
                        {
                            "data": {
                                "issues": {
                                    "nodes": [],
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                }
                            }
                        }
                    ),
                )
            assert "FactoryOpenIssues" in query
            after = variables.get("after")
            open_cursors_seen.append(after)
            start_idx = 0 if after is None else int(str(after).removeprefix("cursor-"))
            end_idx = min(start_idx + 100, total_issues)
            nodes = [
                {
                    "identifier": f"ENG-{idx}",
                    "description": last_description if idx == total_issues else "",
                    "project": {"id": "proj-1"},
                }
                for idx in range(start_idx + 1, end_idx + 1)
            ]
            has_next = end_idx < total_issues
            return HTTPResult(
                200,
                json.dumps(
                    {
                        "data": {
                            "issues": {
                                "nodes": nodes,
                                "pageInfo": {
                                    "hasNextPage": has_next,
                                    "endCursor": f"cursor-{end_idx}" if has_next else None,
                                },
                            }
                        }
                    }
                ),
            )

        source = LivePollSource(
            config,
            environ={"LINEAR_KEY": "test-secret"},
            linear_transport=transport,
            clock=lambda: now[0],
        )
        followups, db_path, _port = _make_sweep_followups(case_dir, now=NOW, projects=config.projects)
        title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
        client = _FakeFollowupClient(
            issues={(REPO, 300): _snapshot(number=300, title=title, body=body, created_at=STALE_AT)},
            open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body),), OTHER_REPO: ()},
        )
        state_refs = tuple(
            TicketRef(repo=OTHER_REPO, ticket_id=f"T{i}-1", tracker="linear")
            for i in range(1, max(0, ordinary_requests_per_cycle - 2) + 1)
        )

        def spend_ordinary_budget() -> None:
            ordinary_calls_this_cycle[0] = 0
            if ordinary_requests_per_cycle > 0:
                source.linear_candidates("orch:v1", exclude=frozenset())
            if state_refs:
                source.linear_states(state_refs)
            assert ordinary_calls_this_cycle[0] == ordinary_requests_per_cycle

        try:
            source.begin_cycle()
            spend_ordinary_budget()
            first = followups.sweep_if_due(
                client, client, now=now[0], extra_open_tickets=source.open_linear_tickets
            )
            assert first.ran is True
            assert first.complete is False
            assert client.closed_issues == []
            calls_after_first = len(open_cursors_seen)

            now[0] = NOW + 60
            source.begin_cycle()
            spend_ordinary_budget()
            skipped = followups.sweep_if_due(
                client, client, now=now[0], extra_open_tickets=source.open_linear_tickets
            )
            assert skipped.ran is False
            assert len(open_cursors_seen) == calls_after_first

            now[0] = NOW + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS
            source.begin_cycle()
            spend_ordinary_budget()
            second = followups.sweep_if_due(
                client, client, now=now[0], extra_open_tickets=source.open_linear_tickets
            )
            assert len(delta_cursors_seen) == 1
            return second, client, open_cursors_seen
        finally:
            source.close()

    res_2001, client_2001, cursors_2001 = run_inventory_case("inv-2001", total_issues=2001)
    assert res_2001.complete is True
    assert res_2001.closed == (FollowupCloseOutcome(REPO, 300, "closed", 1),)
    assert len(client_2001.closed_issues) == 1
    assert len(cursors_2001) == 21
    assert cursors_2001[-1] == "cursor-2000"

    res_1201, client_1201, cursors_1201 = run_inventory_case(
        "inv-1201", total_issues=1201, ordinary_requests_per_cycle=8
    )
    assert res_1201.complete is True
    assert res_1201.closed == (FollowupCloseOutcome(REPO, 300, "closed", 1),)
    assert len(client_1201.closed_issues) == 1
    assert len(cursors_1201) == 13
    assert cursors_1201[-1] == "cursor-1200"

    res_dep, client_dep, cursors_dep = run_inventory_case(
        "inv-2001-dep", total_issues=2001, last_description=f"Depends on: {REPO}#300"
    )
    assert res_dep.complete is True
    assert res_dep.closed == ()
    assert client_dep.closed_issues == []
    assert [(d.group.issue_number, d.reason) for d in res_dep.preserved] == [
        (300, "incoming-dependency")
    ]
    assert len(cursors_dep) == 21


def test_sweep_retry_after_login_rotation_leaves_single_auto_close_notice(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake-rotate"
    fake_dir.mkdir()
    followups, db_path, _port = _make_sweep_followups(fake_dir, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client = _FakeFollowupClient(
        issues={
            (REPO, 300): _snapshot(
                number=300, title=title, body=body, author="factory-old", author_type="User"
            )
        },
        writer_login="factory-old",
        writer_type="User",
    )
    client.close_errors[(REPO, 300)] = RuntimeError("transient close error")
    first = followups.sweep(
        client, client, now=NOW, factory_logins=("factory-old", "factory-new")
    )
    assert first.complete is False
    assert len(client.posted_comments) == 1
    assert client.closed_issues == []

    client.writer_login = "factory-new"
    second = followups.sweep(
        client, client, now=NOW + 60, factory_logins=("factory-old", "factory-new")
    )
    assert second.complete is True
    assert second.closed == (FollowupCloseOutcome(REPO, 300, "closed", 1),)
    assert [c.author for c in client.comments[(REPO, 300)]] == ["factory-old"]
    assert len(client.posted_comments) == 1
    assert client.closed_issues == [(REPO, 300, None, False)]
    assert _filing_statuses(db_path) == [("42", "1001", 300, "auto_closed")]

    gh_dir = tmp_path / "gh-rotate"
    gh_dir.mkdir()
    gh_followups, gh_db, _ = _make_sweep_followups(gh_dir, now=NOW)
    g_title, g_body = _insert_filing(gh_db, ticket_id="43", comment_id="1002", issue_number=301)
    gh_state: dict[str, object] = {
        "login": "factory-old",
        "closed": False,
        "comments": [],
        "fail_close": True,
        "posts": 0,
        "patches": 0,
    }

    def runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        rest = tuple(argv[len(GH) :])
        assert rest[0] == "api"
        args = rest[1:]
        if args == ("user",):
            return GhResult(0, json.dumps({"login": gh_state["login"]}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            open_list = [] if gh_state["closed"] else [{"number": 301, "body": g_body}]
            return GhResult(0, json.dumps(open_list), "")
        if args == (f"repos/{REPO}/issues/301",):
            return GhResult(
                0,
                json.dumps(
                    _issue_json(
                        number=301,
                        state="closed" if gh_state["closed"] else "open",
                        title=g_title,
                        body=g_body,
                        author="factory-old",
                        author_type="User",
                        comments=len(gh_state["comments"]),
                    )
                ),
                "",
            )
        if args == ("--paginate", f"repos/{REPO}/issues/301/comments?per_page=100"):
            return GhResult(0, json.dumps(gh_state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/301/comments"):
            gh_state["posts"] = int(gh_state["posts"]) + 1
            posted_body = args[4].removeprefix("body=")
            cid = 800 + int(gh_state["posts"])
            gh_state["comments"].append(
                {
                    "id": cid,
                    "user": {"login": str(gh_state["login"]), "type": "User"},
                    "body": posted_body,
                    "created_at": _iso(NOW),
                }
            )
            return GhResult(0, json.dumps({"id": cid}), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/301"):
            if gh_state["fail_close"]:
                gh_state["fail_close"] = False
                return GhResult(1, "", "gh: Bad Gateway (HTTP 502)\n")
            gh_state["patches"] = int(gh_state["patches"]) + 1
            gh_state["closed"] = True
            return GhResult(0, json.dumps({"state": "closed"}), "")
        raise AssertionError(f"unexpected gh call: {args}")

    actions_1 = GitHubReviewActions(runner=runner)
    gh_first = gh_followups.sweep(
        actions_1, actions_1, now=NOW, factory_logins=("factory-old", "factory-new")
    )
    assert gh_first.complete is False
    assert gh_state["posts"] == 1
    assert gh_state["patches"] == 0

    gh_state["login"] = "factory-new"
    actions_2 = GitHubReviewActions(runner=runner)
    gh_second = gh_followups.sweep(
        actions_2, actions_2, now=NOW + 60, factory_logins=("factory-old", "factory-new")
    )
    assert gh_second.complete is True
    assert gh_second.closed == (FollowupCloseOutcome(REPO, 301, "closed", 1),)
    assert gh_state["posts"] == 1
    assert gh_state["patches"] == 1
    assert _filing_statuses(gh_db) == [("43", "1002", 301, "auto_closed")]

    case_actions = GitHubReviewActions(runner=runner)
    gh_state["login"] = "Factory-Old"
    marker = auto_close_marker(REPO, 301)
    assert case_actions.issue_has_marker(REPO, 301, marker) is True
    assert case_actions.post_issue_comment_once(REPO, 301, auto_close_comment(REPO, 301), marker) == "801"
    assert gh_state["posts"] == 1


def test_sweep_reconcile_requires_factory_closer_and_leaves_manual_closes_commented(
    tmp_path: Path,
) -> None:
    fake_dir = tmp_path / "manual-none"
    fake_dir.mkdir()
    followups, db_path, _port = _make_sweep_followups(fake_dir, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client = _FakeFollowupClient(
        issues={
            (REPO, 300): _snapshot(
                number=300, title=title, body=body, author="shared-ops", author_type="User"
            )
        },
        writer_login="shared-ops",
        writer_type="User",
    )
    client.close_errors[(REPO, 300)] = SystemExit("crash after notice before close")
    with pytest.raises(SystemExit):
        followups.sweep(client, client, now=NOW)
    assert len(client.posted_comments) == 1
    assert client.closed_issues == []

    client.issues[(REPO, 300)] = _snapshot(
        number=300, state="closed", title=title, body=body, author="shared-ops", author_type="User"
    )
    retry = followups.sweep(client, client, now=NOW + 60)
    assert retry.complete is True
    assert retry.closed == ()
    assert retry.reconciled == ()
    assert [(d.group.issue_number, d.reason) for d in retry.preserved] == [(300, "closed")]
    assert client.closed_issues == []
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]

    no_attempt_dir = tmp_path / "factory-closer-without-attempt"
    no_attempt_dir.mkdir()
    na_followups, na_db, _ = _make_sweep_followups(no_attempt_dir, now=NOW)
    na_title, na_body = _insert_filing(na_db, ticket_id="43", comment_id="1043", issue_number=304)
    na_calls: list[tuple[str, ...]] = []

    def no_attempt_runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        na_calls.append(args)
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            return GhResult(0, "[]", "")
        if args == (f"repos/{REPO}/issues/304",):
            payload = _issue_json(
                number=304,
                state="closed",
                title=na_title,
                body=na_body,
                author="shared-ops",
                author_type="User",
                comments=1,
            )
            payload["closed_by"] = {"login": "shared-ops", "type": "User"}
            return GhResult(0, json.dumps(payload), "")
        raise AssertionError(f"unexpected gh call: {args}")

    na_actions = GitHubReviewActions(runner=no_attempt_runner)
    na_res = na_followups.sweep(na_actions, na_actions, now=NOW)
    assert na_res.complete is True
    assert na_res.closed == ()
    assert na_res.reconciled == ()
    assert [(d.group.issue_number, d.reason) for d in na_res.preserved] == [(304, "closed")]
    assert all("-X" not in call for call in na_calls)
    assert _filing_statuses(na_db) == [("43", "1043", 304, "commented")]

    for case_name, closed_by, expect_reconciled in (
        ("human-closer", {"login": "alice", "type": "User"}, False),
        ("unrelated-bot-closer", {"login": "stale[bot]", "type": "Bot"}, False),
        ("factory-closer", {"login": "shared-ops", "type": "User"}, True),
    ):
        case_dir = tmp_path / case_name
        case_dir.mkdir()
        c_followups, c_db, _ = _make_sweep_followups(case_dir, now=NOW)
        c_title, c_body = _insert_filing(c_db, ticket_id="44", comment_id="1044", issue_number=305)
        c_state: dict[str, object] = {
            "state": "open",
            "body": c_body,
            "closed_by": None,
            "comments": [],
            "reconciling": False,
        }
        reconcile_calls: list[tuple[str, ...]] = []

        def runner(
            argv: Sequence[str],
            timeout: float,
            *,
            c_title: str = c_title,
            closed_by: dict[str, str] = closed_by,
            expect_reconciled: bool = expect_reconciled,
            c_state: dict[str, object] = c_state,
            reconcile_calls: list[tuple[str, ...]] = reconcile_calls,
        ) -> GhResult:
            assert timeout > 0
            rest = tuple(argv[len(GH) :])
            assert rest[0] == "api"
            args = rest[1:]
            if c_state["reconciling"]:
                reconcile_calls.append(args)
            if args == ("user",):
                return GhResult(0, json.dumps({"login": "shared-ops"}), "")
            if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
                open_list = (
                    []
                    if c_state["state"] != "open"
                    else [{"number": 305, "body": c_state["body"]}]
                )
                return GhResult(0, json.dumps(open_list), "")
            if args == (f"repos/{REPO}/issues/305",):
                payload = _issue_json(
                    number=305,
                    state=str(c_state["state"]),
                    title=c_title,
                    body=str(c_state["body"]),
                    author="shared-ops",
                    author_type="User",
                    comments=len(c_state["comments"]),
                )
                payload["closed_by"] = c_state["closed_by"]
                return GhResult(0, json.dumps(payload), "")
            if args == ("--paginate", f"repos/{REPO}/issues/305/comments?per_page=100"):
                return GhResult(0, json.dumps(c_state["comments"]), "")
            if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/305/comments"):
                posted_body = args[4].removeprefix("body=")
                c_state["comments"] = [
                    {
                        "id": 501,
                        "user": {"login": "shared-ops", "type": "User"},
                        "body": posted_body,
                        "created_at": _iso(NOW - 10),
                    }
                ]
                return GhResult(0, json.dumps({"id": 501}), "")
            if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/305"):
                c_state["state"] = "closed"
                c_state["closed_by"] = closed_by
                if expect_reconciled:
                    _apply_patch_fields(args[3:], c_state)
                raise SystemExit("simulated crash during close")
            raise AssertionError(f"unexpected gh call: {args}")

        actions = GitHubReviewActions(runner=runner)
        with pytest.raises(SystemExit, match="simulated crash during close"):
            c_followups.sweep(actions, actions, now=NOW)
        c_state["reconciling"] = True
        res = c_followups.sweep(actions, actions, now=NOW + 60)
        assert res.complete is True
        assert res.closed == ()
        assert all("-X" not in call for call in reconcile_calls)
        if expect_reconciled:
            assert res.reconciled == (FollowupCloseOutcome(REPO, 305, "reconciled", 1),)
            assert res.preserved == ()
            assert _filing_statuses(c_db) == [("44", "1044", 305, "auto_closed")]
        else:
            assert res.reconciled == ()
            assert [(d.group.issue_number, d.reason) for d in res.preserved] == [(305, "closed")]
            assert _filing_statuses(c_db) == [("44", "1044", 305, "commented")]




def test_dispatcher_sweep_skips_unconfigured_repos_and_never_falls_back_to_reader_writer(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "orch.db"
    now = [NOW]
    title, body, _ = _followup_payload(repo=REPO, pr=42, round_number=4, comment_id="1001")
    client = _FakeFollowupClient(
        issues={
            (REPO, 300): _snapshot(
                repo=REPO,
                number=300,
                title=title,
                body=body,
                labels=("queue:ready",),
                created_at=STALE_AT,
            )
        },
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body),), OTHER_REPO: ()},
    )
    dispatcher_1 = _make_dispatcher(
        db_path,
        clock=lambda: now[0],
        review_actions={REPO: client, OTHER_REPO: client},
        projects=(
            Project(repo=REPO, intake=Intake(label="queue:ready")),
            Project(repo=OTHER_REPO),
        ),
        followup_reader=client,
    )
    _insert_filing(db_path, repo=REPO, ticket_id="42", comment_id="1001", issue_number=300)

    source = _EmptyPollSource()
    dispatcher_1.poll_once(source)
    assert client.posted_comments == []
    assert client.closed_issues == []
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]

    reads_before = len(client.open_ticket_reads)
    issue_reads_before = len(client.issue_reads)
    now[0] = NOW + FOLLOWUP_SWEEP_SECONDS
    dispatcher_2 = _make_dispatcher(
        db_path,
        clock=lambda: now[0],
        review_actions={OTHER_REPO: client},
        projects=(Project(repo=OTHER_REPO),),
        followup_reader=client,
    )
    dispatcher_2.poll_once(source)
    assert client.posted_comments == []
    assert client.closed_issues == []
    assert client.issues[(REPO, 300)].state == "open"
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]
    assert REPO not in client.open_ticket_reads[reads_before:]
    assert all(repo != REPO for repo, _ in client.issue_reads[issue_reads_before:])
    assert dispatcher_2.followups.sweep_schedule() == FollowupSweepSchedule(
        last_completed_at=now[0], retry_at=None, failures=0
    )

    no_proj_db = tmp_path / "no_proj.db"
    no_proj_client = _FakeFollowupClient(
        issues={(REPO, 300): _snapshot(repo=REPO, number=300, title=title, body=body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body),)},
    )
    no_proj_dispatcher = _make_dispatcher(
        no_proj_db,
        clock=lambda: NOW,
        review_actions={OTHER_REPO: no_proj_client},
        projects=(),
        followup_reader=no_proj_client,
    )
    _insert_filing(no_proj_db, repo=REPO, ticket_id="42", comment_id="1001", issue_number=300)
    no_proj_dispatcher.poll_once(source)
    assert no_proj_client.posted_comments == []
    assert no_proj_client.closed_issues == []
    assert no_proj_client.issues[(REPO, 300)].state == "open"
    assert _filing_statuses(no_proj_db) == [("42", "1001", 300, "commented")]


def test_sweep_if_due_backs_off_from_completion_time_for_slow_sweeps(tmp_path: Path) -> None:
    db_path = tmp_path / "slow_fail.db"
    now = [0.0]

    class _SlowReader(_FakeFollowupClient):
        def read_followup_issue(self, repo: str, number: int) -> FollowupIssueSnapshot:
            now[0] += 15.0
            return super().read_followup_issue(repo, number)

    issues: dict[tuple[str, int], FollowupIssueSnapshot | BaseException] = {}
    open_list: list[OpenTicketRef] = []
    client = _SlowReader(issues=issues)
    dispatcher = _make_dispatcher(
        db_path,
        clock=lambda: now[0],
        review_actions=client,
        projects=(Project(repo=REPO),),
        followup_reader=client,
        followup_writer=client,
    )
    for idx in range(1, 62):
        issue_num = 300 + idx
        title, body = _insert_filing(
            db_path,
            ticket_id=str(idx),
            comment_id=str(1000 + idx),
            issue_number=issue_num,
            created_at=-FOLLOWUP_STALE_SECONDS - 10,
        )
        if idx <= 60:
            issues[(REPO, issue_num)] = _snapshot(
                number=issue_num,
                title=title,
                body=body,
                labels=("urgent",),
                created_at=-FOLLOWUP_STALE_SECONDS - 10,
            )
            open_list.append(OpenTicketRef(github_ref(REPO, issue_num), body))
        else:
            issues[(REPO, issue_num)] = RuntimeError("503 unavailable")
    client.open_tickets = {REPO: tuple(open_list)}

    source = _EmptyPollSource()
    dispatcher.poll_once(source)
    assert now[0] == 915.0
    assert len(client.open_ticket_reads) == 1
    assert dispatcher.followups.sweep_schedule() == FollowupSweepSchedule(
        last_completed_at=None, retry_at=1815.0, failures=1
    )

    now[0] = 975.0
    dispatcher.poll_once(source)
    assert len(client.open_ticket_reads) == 1

    now[0] = 1814.0
    dispatcher.poll_once(source)
    assert len(client.open_ticket_reads) == 1

    now[0] = 1815.0
    dispatcher.poll_once(source)
    assert len(client.open_ticket_reads) == 2

    ok_db = tmp_path / "slow_ok.db"
    ok_now = [0.0]

    class _SlowOkClient(_FakeFollowupClient):
        def read_followup_issue(self, repo: str, number: int) -> FollowupIssueSnapshot:
            ok_now[0] += 120.0
            return super().read_followup_issue(repo, number)

    ok_client = _SlowOkClient()
    ok_dispatcher = _make_dispatcher(
        ok_db,
        clock=lambda: ok_now[0],
        review_actions=ok_client,
        projects=(Project(repo=REPO),),
        followup_reader=ok_client,
        followup_writer=ok_client,
    )
    ok_title, ok_body = _insert_filing(
        ok_db,
        ticket_id="99",
        comment_id="1099",
        issue_number=399,
        created_at=-FOLLOWUP_STALE_SECONDS - 10,
    )
    ok_client.issues[(REPO, 399)] = _snapshot(
        number=399,
        title=ok_title,
        body=ok_body,
        labels=("urgent",),
        created_at=-FOLLOWUP_STALE_SECONDS - 10,
    )
    ok_dispatcher.poll_once(source)
    assert ok_now[0] == 120.0
    assert ok_dispatcher.followups.sweep_schedule() == FollowupSweepSchedule(
        last_completed_at=120.0, retry_at=None, failures=0
    )


def _linear_sweep_config(case_dir: Path) -> object:
    orch_yml = case_dir / "orch.yml"
    orch_yml.write_text(
        "poll_seconds: 60\n"
        "linear:\n"
        "  api_key_env: LINEAR_KEY\n"
        "trusted_logins:\n"
        "  factory-bot: [grok-bot]\n"
        "trusted_linear_users:\n"
        "  linear:user-1: [grok-bot]\n"
        "projects:\n"
        f"  - repo: {REPO}\n"
        f"  - repo: {OTHER_REPO}\n"
        "    linear_project_ids: [proj-1]\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(orch_yml)
    assert config is not None
    assert [f for f in findings if f.severity == "error"] == []
    return config


def _scripted_linear_inventory_transport(
    issues: list[dict[str, object]],
    *,
    cursors_seen: list[tuple[str, str | None]],
    delta_error: HTTPResult | None = None,
):
    def transport(url: str, headers: object, body: bytes, timeout: float) -> HTTPResult:
        del url, headers, timeout
        payload = json.loads(body.decode("utf-8"))
        query = str(payload.get("query", ""))
        variables = payload.get("variables", {})
        after = variables.get("after")
        if "updatedSince" in variables or "UpdatedSince" in query:
            cursors_seen.append(("delta", after))
            if delta_error is not None:
                return delta_error
            since_iso = str(variables["updatedSince"])
            filtered = [item for item in issues if str(item["updatedAt"]) >= since_iso]
            start_idx = 0 if after is None else int(str(after).removeprefix("delta-"))
            end_idx = min(start_idx + 100, len(filtered))
            has_next = end_idx < len(filtered)
            nodes = [
                {
                    "identifier": item["identifier"],
                    "description": item["description"],
                    "project": {"id": "proj-1"},
                }
                for item in filtered[start_idx:end_idx]
            ]
            return HTTPResult(
                200,
                json.dumps(
                    {
                        "data": {
                            "issues": {
                                "nodes": nodes,
                                "pageInfo": {
                                    "hasNextPage": has_next,
                                    "endCursor": f"delta-{end_idx}" if has_next else None,
                                },
                            }
                        }
                    }
                ),
            )
        assert "FactoryOpenIssues" in query
        cursors_seen.append(("scan", after))
        start_idx = 0 if after is None else int(str(after).removeprefix("cursor-"))
        end_idx = min(start_idx + 100, len(issues))
        has_next = end_idx < len(issues)
        nodes = [
            {
                "identifier": item["identifier"],
                "description": item["description"],
                "project": {"id": "proj-1"},
            }
            for item in issues[start_idx:end_idx]
        ]
        return HTTPResult(
            200,
            json.dumps(
                {
                    "data": {
                        "issues": {
                            "nodes": nodes,
                            "pageInfo": {
                                "hasNextPage": has_next,
                                "endCursor": f"cursor-{end_idx}" if has_next else None,
                            },
                        }
                    }
                }
            ),
        )

    return transport


def test_f2_linear_inventory_completes_across_fresh_sources_and_over_10000_issues(
    tmp_path: Path,
) -> None:
    fresh_dir = tmp_path / "fresh-2001"
    fresh_dir.mkdir()
    config = _linear_sweep_config(fresh_dir)
    now = [NOW]
    issues_2001: list[dict[str, object]] = [
        {"identifier": f"ENG-{idx}", "description": "", "updatedAt": _iso(NOW - 3600)}
        for idx in range(1, 2002)
    ]
    cursors_2001: list[tuple[str, str | None]] = []
    transport_2001 = _scripted_linear_inventory_transport(issues_2001, cursors_seen=cursors_2001)
    followups, db_path, _port = _make_sweep_followups(fresh_dir, now=NOW, projects=config.projects)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client = _FakeFollowupClient(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body),), OTHER_REPO: ()},
    )

    def run_once_with_fresh_source() -> FollowupSweepResult:
        src = LivePollSource(
            config,
            environ={"LINEAR_KEY": "test-secret"},
            linear_transport=transport_2001,
            clock=lambda: now[0],
        )
        try:
            src.begin_cycle()
            return followups.sweep_if_due(
                client, client, now=now[0], extra_open_tickets=src.open_linear_tickets
            )
        finally:
            src.close()

    first = run_once_with_fresh_source()
    assert first.ran is True
    assert first.complete is False
    assert client.closed_issues == []
    schedule = followups.sweep_schedule()
    assert schedule.retry_at is not None

    now[0] = schedule.retry_at
    second = run_once_with_fresh_source()
    assert second.ran is True
    assert second.complete is True
    assert second.closed == (FollowupCloseOutcome(REPO, 300, "closed", 1),)
    assert _filing_statuses(db_path) == [("42", "1001", 300, "auto_closed")]
    scan_cursors = [cursor for kind, cursor in cursors_2001 if kind == "scan"]
    assert scan_cursors.count(None) == 1
    assert scan_cursors[-1] == "cursor-2000"

    large_dir = tmp_path / "large-10001"
    large_dir.mkdir()
    large_config = _linear_sweep_config(large_dir)
    large_now = [NOW]
    issues_10001: list[dict[str, object]] = [
        {"identifier": f"BIG-{idx}", "description": "", "updatedAt": _iso(NOW - 3600)}
        for idx in range(1, 10002)
    ]
    cursors_10001: list[tuple[str, str | None]] = []
    transport_10001 = _scripted_linear_inventory_transport(
        issues_10001, cursors_seen=cursors_10001
    )
    large_followups, large_db, _ = _make_sweep_followups(
        large_dir, now=NOW, projects=large_config.projects
    )
    l_title, l_body = _insert_filing(large_db, ticket_id="43", comment_id="1002", issue_number=301)
    large_client = _FakeFollowupClient(
        issues={(REPO, 301): _snapshot(number=301, title=l_title, body=l_body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 301), l_body),), OTHER_REPO: ()},
    )
    final_result: FollowupSweepResult | None = None
    for _attempt in range(8):
        src = LivePollSource(
            large_config,
            environ={"LINEAR_KEY": "test-secret"},
            linear_transport=transport_10001,
            clock=lambda: large_now[0],
        )
        try:
            src.begin_cycle()
            final_result = large_followups.sweep_if_due(
                large_client,
                large_client,
                now=large_now[0],
                extra_open_tickets=src.open_linear_tickets,
            )
        finally:
            src.close()
        if final_result.complete:
            break
        assert large_client.closed_issues == []
        next_retry = large_followups.sweep_schedule().retry_at
        assert next_retry is not None
        large_now[0] = next_retry

    assert final_result is not None
    assert final_result.complete is True
    assert final_result.closed == (FollowupCloseOutcome(REPO, 301, "closed", 1),)
    assert _filing_statuses(large_db) == [("43", "1002", 301, "auto_closed")]
    large_scan_cursors = [cursor for kind, cursor in cursors_10001 if kind == "scan"]
    assert large_scan_cursors.count(None) == 1
    assert large_scan_cursors[-1] == "cursor-10000"


def test_f8_resumed_linear_inventory_refreshes_dependencies_added_to_earlier_pages(
    tmp_path: Path,
) -> None:
    edit_dir = tmp_path / "edit-earlier-page"
    edit_dir.mkdir()
    config = _linear_sweep_config(edit_dir)
    now = [NOW]
    issues: list[dict[str, object]] = [
        {"identifier": f"ENG-{idx}", "description": "", "updatedAt": _iso(NOW - 3600)}
        for idx in range(1, 2002)
    ]
    cursors: list[tuple[str, str | None]] = []
    transport = _scripted_linear_inventory_transport(issues, cursors_seen=cursors)
    source = LivePollSource(
        config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=transport,
        clock=lambda: now[0],
    )
    followups, db_path, _port = _make_sweep_followups(edit_dir, now=NOW, projects=config.projects)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client = _FakeFollowupClient(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body),), OTHER_REPO: ()},
    )
    try:
        source.begin_cycle()
        first = followups.sweep_if_due(
            client, client, now=now[0], extra_open_tickets=source.open_linear_tickets
        )
        assert first.complete is False
        assert client.closed_issues == []

        issues[0]["description"] = f"Depends on: {REPO}#300"
        issues[0]["updatedAt"] = _iso(NOW + 300)

        now[0] = NOW + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS
        source.begin_cycle()
        second = followups.sweep_if_due(
            client, client, now=now[0], extra_open_tickets=source.open_linear_tickets
        )
    finally:
        source.close()

    assert second.complete is True
    assert second.closed == ()
    assert client.closed_issues == []
    assert [(d.group.issue_number, d.reason) for d in second.preserved] == [
        (300, "incoming-dependency")
    ]
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]
    assert any(kind == "delta" for kind, _ in cursors)

    err_dir = tmp_path / "delta-error"
    err_dir.mkdir()
    err_config = _linear_sweep_config(err_dir)
    err_now = [NOW]
    err_issues: list[dict[str, object]] = [
        {"identifier": f"ERR-{idx}", "description": "", "updatedAt": _iso(NOW - 3600)}
        for idx in range(1, 2002)
    ]
    err_cursors: list[tuple[str, str | None]] = []
    err_transport = _scripted_linear_inventory_transport(
        err_issues, cursors_seen=err_cursors, delta_error=HTTPResult(500, "")
    )
    err_source = LivePollSource(
        err_config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=err_transport,
        clock=lambda: err_now[0],
    )
    err_followups, err_db, _ = _make_sweep_followups(err_dir, now=NOW, projects=err_config.projects)
    e_title, e_body = _insert_filing(err_db, ticket_id="44", comment_id="1004", issue_number=302)
    err_client = _FakeFollowupClient(
        issues={(REPO, 302): _snapshot(number=302, title=e_title, body=e_body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 302), e_body),), OTHER_REPO: ()},
    )
    try:
        err_source.begin_cycle()
        assert (
            err_followups.sweep_if_due(
                err_client, err_client, now=err_now[0], extra_open_tickets=err_source.open_linear_tickets
            ).complete
            is False
        )
        err_now[0] = NOW + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS
        err_source.begin_cycle()
        failed_delta = err_followups.sweep_if_due(
            err_client, err_client, now=err_now[0], extra_open_tickets=err_source.open_linear_tickets
        )
    finally:
        err_source.close()

    assert failed_delta.complete is False
    assert failed_delta.closed == ()
    assert err_client.closed_issues == []
    assert _filing_statuses(err_db) == [("44", "1004", 302, "commented")]


def test_f4_shared_login_pre_patch_manual_close_never_reconciles_while_post_patch_crash_does(
    tmp_path: Path,
) -> None:
    race_dir = tmp_path / "shared-pre-patch"
    race_dir.mkdir()
    followups, db_path, _port = _make_sweep_followups(race_dir, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    state: dict[str, object] = {
        "state": "open",
        "closed_by": None,
        "comments": [],
        "posts": 0,
        "patches": 0,
    }

    def runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "shared-ops"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            open_list = [] if state["state"] != "open" else [{"number": 300, "body": body}]
            return GhResult(0, json.dumps(open_list), "")
        if args == (f"repos/{REPO}/issues/300",):
            payload = _issue_json(
                number=300,
                state=str(state["state"]),
                title=title,
                body=body,
                created_at=STALE_AT,
                author="shared-ops",
                author_type="User",
                comments=len(state["comments"]),
            )
            payload["closed_by"] = state["closed_by"]
            return GhResult(0, json.dumps(payload), "")
        if args == ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"):
            return GhResult(0, json.dumps(state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/300/comments"):
            state["posts"] = int(state["posts"]) + 1
            posted_body = args[4].removeprefix("body=")
            state["comments"].append(
                {
                    "id": 47,
                    "user": {"login": "shared-ops", "type": "User"},
                    "body": posted_body,
                    "created_at": _iso(NOW),
                }
            )
            state["state"] = "closed"
            state["closed_by"] = {"login": "shared-ops", "type": "User"}
            return GhResult(0, json.dumps({"id": 47}), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/300"):
            state["patches"] = int(state["patches"]) + 1
            return GhResult(0, json.dumps({"state": "closed"}), "")
        raise AssertionError(f"unexpected gh call: {args}")

    actions = GitHubReviewActions(runner=runner)
    first = followups.sweep_if_due(
        actions, actions, now=NOW, factory_logins=("shared-ops",)
    )
    assert first.complete is True
    assert first.closed == ()
    assert first.reconciled == ()
    assert state["patches"] == 0
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]

    next_week = followups.sweep_if_due(
        actions,
        actions,
        now=NOW + FOLLOWUP_SWEEP_SECONDS,
        factory_logins=("shared-ops",),
    )
    assert next_week.ran is True
    assert next_week.complete is True
    assert next_week.closed == ()
    assert next_week.reconciled == ()
    assert [(d.group.issue_number, d.reason) for d in next_week.preserved] == [(300, "closed")]
    assert state["patches"] == 0
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]

    crash_dir = tmp_path / "post-patch-crash"
    crash_dir.mkdir()
    c_followups, c_db, _ = _make_sweep_followups(crash_dir, now=NOW)
    c_title, c_body = _insert_filing(c_db, ticket_id="43", comment_id="1001", issue_number=301)
    _insert_filing(
        c_db,
        ticket_id="43",
        comment_id="1002",
        round_number=5,
        title=c_title,
        body=c_body,
        issue_number=301,
    )
    c_state: dict[str, object] = {
        "state": "open",
        "body": c_body,
        "closed_by": None,
        "comments": [],
        "posts": 0,
        "patches": 0,
    }

    def crash_runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "shared-ops"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            open_list = (
                [] if c_state["state"] != "open" else [{"number": 301, "body": c_state["body"]}]
            )
            return GhResult(0, json.dumps(open_list), "")
        if args == (f"repos/{REPO}/issues/301",):
            payload = _issue_json(
                number=301,
                state=str(c_state["state"]),
                title=c_title,
                body=str(c_state["body"]),
                created_at=STALE_AT,
                author="shared-ops",
                author_type="User",
                comments=len(c_state["comments"]),
            )
            payload["closed_by"] = c_state["closed_by"]
            return GhResult(0, json.dumps(payload), "")
        if args == ("--paginate", f"repos/{REPO}/issues/301/comments?per_page=100"):
            return GhResult(0, json.dumps(c_state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/301/comments"):
            c_state["posts"] = int(c_state["posts"]) + 1
            posted_body = args[4].removeprefix("body=")
            c_state["comments"].append(
                {
                    "id": 55,
                    "user": {"login": "shared-ops", "type": "User"},
                    "body": posted_body,
                    "created_at": _iso(NOW),
                }
            )
            return GhResult(0, json.dumps({"id": 55}), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/301"):
            c_state["patches"] = int(c_state["patches"]) + 1
            _apply_patch_fields(args[3:], c_state)
            c_state["closed_by"] = {"login": "shared-ops", "type": "User"}
            raise SystemExit("crash after remote PATCH before local DB update")
        raise AssertionError(f"unexpected gh call: {args}")

    c_actions = GitHubReviewActions(runner=crash_runner)
    with pytest.raises(SystemExit, match="crash after remote PATCH"):
        c_followups.sweep(c_actions, c_actions, now=NOW, factory_logins=("shared-ops",))
    assert c_state["posts"] == 1
    assert c_state["patches"] == 1
    assert _filing_statuses(c_db) == [
        ("43", "1001", 301, "commented"),
        ("43", "1002", 301, "commented"),
    ]

    recovered = c_followups.sweep(c_actions, c_actions, now=NOW + 60, factory_logins=("shared-ops",))
    assert recovered.complete is True
    assert recovered.closed == ()
    assert recovered.reconciled == (FollowupCloseOutcome(REPO, 301, "reconciled", 2),)
    assert c_state["posts"] == 1
    assert c_state["patches"] == 1
    assert _filing_statuses(c_db) == [
        ("43", "1001", 301, "auto_closed"),
        ("43", "1002", 301, "auto_closed"),
    ]


def test_f9_deleted_or_altered_notice_before_close_defers_without_patch(tmp_path: Path) -> None:
    deleted_dir = tmp_path / "deleted-notice"
    deleted_dir.mkdir()
    followups, db_path, _port = _make_sweep_followups(deleted_dir, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    events: list[str] = []
    state: dict[str, object] = {"comments": [], "patches": 0}

    def deleted_runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "factory-bot"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            return GhResult(0, json.dumps([{"number": 300, "body": body}]), "")
        if args == (f"repos/{REPO}/issues/300",):
            return GhResult(
                0,
                json.dumps(
                    _issue_json(
                        number=300,
                        state="open",
                        title=title,
                        body=body,
                        created_at=STALE_AT,
                        author="factory-bot",
                        author_type="User",
                        comments=len(state["comments"]),
                    )
                ),
                "",
            )
        if args == ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"):
            return GhResult(0, json.dumps(state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/300/comments"):
            events.append("notice posted")
            events.append("notice deleted by maintainer")
            state["comments"] = []
            return GhResult(0, json.dumps({"id": 47}), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/300"):
            events.append("PATCH close")
            state["patches"] = int(state["patches"]) + 1
            return GhResult(0, json.dumps({"state": "closed"}), "")
        raise AssertionError(f"unexpected gh call: {args}")

    actions = GitHubReviewActions(runner=deleted_runner)
    result = followups.sweep(actions, actions, now=NOW, factory_logins=("factory-bot",))
    assert result.complete is False
    assert result.closed == ()
    assert state["patches"] == 0
    assert events == ["notice posted", "notice deleted by maintainer"]
    assert [(item.issue_number, item.reason) for item in result.deferred] == [
        (300, "notice-missing")
    ]
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]

    edited_dir = tmp_path / "edited-bot-notice"
    edited_dir.mkdir()
    e_followups, e_db, _ = _make_sweep_followups(edited_dir, now=NOW)
    e_title, e_body = _insert_filing(e_db, ticket_id="43", comment_id="1002", issue_number=301)
    e_state: dict[str, object] = {"comments": [], "patches": 0}

    def edited_runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "factory[bot]"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            return GhResult(0, json.dumps([{"number": 301, "body": e_body}]), "")
        if args == (f"repos/{REPO}/issues/301",):
            return GhResult(
                0,
                json.dumps(
                    _issue_json(
                        number=301,
                        state="open",
                        title=e_title,
                        body=e_body,
                        created_at=STALE_AT,
                        author="factory[bot]",
                        author_type="Bot",
                        comments=len(e_state["comments"]),
                    )
                ),
                "",
            )
        if args == ("--paginate", f"repos/{REPO}/issues/301/comments?per_page=100"):
            return GhResult(0, json.dumps(e_state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/301/comments"):
            e_state["comments"] = [
                {
                    "id": 48,
                    "user": {"login": "factory[bot]", "type": "Bot"},
                    "body": "Edited without restoration instruction.",
                    "created_at": _iso(NOW),
                }
            ]
            return GhResult(0, json.dumps({"id": 48}), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/301"):
            e_state["patches"] = int(e_state["patches"]) + 1
            return GhResult(0, json.dumps({"state": "closed"}), "")
        raise AssertionError(f"unexpected gh call: {args}")

    e_actions = GitHubReviewActions(runner=edited_runner)
    e_result = e_followups.sweep(e_actions, e_actions, now=NOW)
    assert e_result.complete is False
    assert e_result.closed == ()
    assert e_state["patches"] == 0
    assert [(item.issue_number, item.reason) for item in e_result.deferred] == [
        (301, "notice-missing")
    ]
    assert _filing_statuses(e_db) == [("43", "1002", 301, "commented")]

    group = FollowupFilingGroup(
        repo=REPO,
        issue_number=300,
        ticket_ids=("42",),
        comment_ids=("1001",),
        titles=(title,),
    )
    snap = _snapshot(number=300, title=title, body=body, created_at=STALE_AT, comment_count=0)
    decision = evaluate_followup_eligibility(
        group, snap, (), referenced_by_open=(), now=NOW, own_notice_comment_id="47"
    )
    assert decision.eligible is False
    assert decision.reason == "notice-missing"


def test_f2_linear_inventory_fails_closed_on_consecutive_empty_pages(tmp_path: Path) -> None:
    config = _linear_sweep_config(tmp_path)
    calls = [0]

    def empty_transport(url: str, headers: object, body: bytes, timeout: float) -> HTTPResult:
        del url, headers, body, timeout
        calls[0] += 1
        return HTTPResult(
            200,
            json.dumps(
                {
                    "data": {
                        "issues": {
                            "nodes": [],
                            "pageInfo": {
                                "hasNextPage": True,
                                "endCursor": f"empty-{calls[0]}",
                            },
                        }
                    }
                }
            ),
        )

    followups, _db, _port = _make_sweep_followups(tmp_path, now=NOW, projects=config.projects)
    source = LivePollSource(
        config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=empty_transport,
        clock=lambda: NOW,
    )
    try:
        source.begin_cycle()
        with pytest.raises(PollSourceError, match="empty pages"):
            source.open_linear_tickets(store=followups.linear_inventory_store())
    finally:
        source.close()
    assert calls[0] == 5
    assert followups.linear_inventory_store().load() is None


def test_f4_failed_patch_cleared_when_reobserved_open_and_pre_close_crash_never_reconciles(
    tmp_path: Path,
) -> None:
    open_clear_dir = tmp_path / "failed-patch-then-open"
    open_clear_dir.mkdir()
    followups, db_path, _port = _make_sweep_followups(open_clear_dir, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client = _FakeFollowupClient(
        issues={
            (REPO, 300): _snapshot(
                number=300, title=title, body=body, author="shared-ops", author_type="User"
            )
        },
        writer_login="shared-ops",
        writer_type="User",
    )
    client.close_errors[(REPO, 300)] = RuntimeError("transient 502; remote stayed open")
    first = followups.sweep(client, client, now=NOW, factory_logins=("shared-ops",))
    assert first.complete is False
    assert len(client.posted_comments) == 1
    assert client.closed_issues == []

    client.issues[(REPO, 300)] = _snapshot(
        number=300,
        title=title,
        body=body,
        labels=("factory:ready",),
        author="shared-ops",
        author_type="User",
    )
    observed_open = followups.sweep(client, client, now=NOW + 60, factory_logins=("shared-ops",))
    assert observed_open.complete is True
    assert [(d.group.issue_number, d.reason) for d in observed_open.preserved] == [
        (300, "promotion-label")
    ]

    client.issues[(REPO, 300)] = _snapshot(
        number=300,
        state="closed",
        title=title,
        body=body,
        labels=(),
        author="shared-ops",
        author_type="User",
        closed_by="shared-ops",
        closed_by_type="User",
    )
    client.open_tickets = {REPO: ()}
    manual_close = followups.sweep(client, client, now=NOW + 120, factory_logins=("shared-ops",))
    assert manual_close.complete is True
    assert manual_close.reconciled == ()
    assert [(d.group.issue_number, d.reason) for d in manual_close.preserved] == [(300, "closed")]
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]

    pre_close_dir = tmp_path / "pre-close-crash"
    pre_close_dir.mkdir()
    p_followups, p_db, _ = _make_sweep_followups(pre_close_dir, now=NOW)
    p_title, p_body = _insert_filing(p_db, ticket_id="43", comment_id="1002", issue_number=301)
    p_state: dict[str, object] = {
        "state": "open",
        "closed_by": None,
        "comments": [],
        "crash_on_recheck": True,
    }

    def pre_close_runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "shared-ops"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            open_list = [] if p_state["state"] != "open" else [{"number": 301, "body": p_body}]
            return GhResult(0, json.dumps(open_list), "")
        if args == (f"repos/{REPO}/issues/301",):
            if p_state["comments"] and p_state["crash_on_recheck"]:
                p_state["crash_on_recheck"] = False
                raise SystemExit("crash after notice before close attempt")
            payload = _issue_json(
                number=301,
                state=str(p_state["state"]),
                title=p_title,
                body=p_body,
                created_at=STALE_AT,
                author="shared-ops",
                author_type="User",
                comments=len(p_state["comments"]),
            )
            payload["closed_by"] = p_state["closed_by"]
            return GhResult(0, json.dumps(payload), "")
        if args == ("--paginate", f"repos/{REPO}/issues/301/comments?per_page=100"):
            return GhResult(0, json.dumps(p_state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/301/comments"):
            posted_body = args[4].removeprefix("body=")
            p_state["comments"] = [
                {
                    "id": 91,
                    "user": {"login": "shared-ops", "type": "User"},
                    "body": posted_body,
                    "created_at": _iso(NOW),
                }
            ]
            return GhResult(0, json.dumps({"id": 91}), "")
        raise AssertionError(f"unexpected gh call: {args}")

    p_actions = GitHubReviewActions(runner=pre_close_runner)
    with pytest.raises(SystemExit, match="crash after notice before close attempt"):
        p_followups.sweep(p_actions, p_actions, now=NOW, factory_logins=("shared-ops",))

    p_state["state"] = "closed"
    p_state["closed_by"] = {"login": "shared-ops", "type": "User"}
    after_manual = p_followups.sweep(
        p_actions, p_actions, now=NOW + 60, factory_logins=("shared-ops",)
    )
    assert after_manual.complete is True
    assert after_manual.reconciled == ()
    assert [(d.group.issue_number, d.reason) for d in after_manual.preserved] == [(301, "closed")]
    assert _filing_statuses(p_db) == [("43", "1002", 301, "commented")]


def test_f8_delta_catches_newly_created_issues_and_converges_across_multi_cycle_delta(
    tmp_path: Path,
) -> None:
    new_dir = tmp_path / "new-issue-during-retry"
    new_dir.mkdir()
    config = _linear_sweep_config(new_dir)
    now = [NOW]
    issues: list[dict[str, object]] = [
        {"identifier": f"ENG-{idx}", "description": "", "updatedAt": _iso(NOW - 3600)}
        for idx in range(1, 2002)
    ]
    cursors: list[tuple[str, str | None]] = []
    transport = _scripted_linear_inventory_transport(issues, cursors_seen=cursors)
    followups, db_path, _port = _make_sweep_followups(new_dir, now=NOW, projects=config.projects)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client = _FakeFollowupClient(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body),), OTHER_REPO: ()},
    )
    source = LivePollSource(
        config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=transport,
        clock=lambda: now[0],
    )
    try:
        source.begin_cycle()
        assert (
            followups.sweep_if_due(
                client, client, now=now[0], extra_open_tickets=source.open_linear_tickets
            ).complete
            is False
        )
        issues.append(
            {
                "identifier": "ENG-9999",
                "description": f"Depends on: {REPO}#300",
                "updatedAt": _iso(NOW + 400),
            }
        )
        now[0] = NOW + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS
        source.begin_cycle()
        second = followups.sweep_if_due(
            client, client, now=now[0], extra_open_tickets=source.open_linear_tickets
        )
    finally:
        source.close()
    assert second.complete is True
    assert second.closed == ()
    assert [(d.group.issue_number, d.reason) for d in second.preserved] == [
        (300, "incoming-dependency")
    ]

    multi_dir = tmp_path / "multi-cycle-delta"
    multi_dir.mkdir()
    m_config = _linear_sweep_config(multi_dir)
    m_now = [NOW]
    m_issues: list[dict[str, object]] = [
        {"identifier": f"MD-{idx}", "description": "", "updatedAt": _iso(NOW - 3600)}
        for idx in range(1, 2002)
    ]
    m_cursors: list[tuple[str, str | None]] = []
    m_transport = _scripted_linear_inventory_transport(m_issues, cursors_seen=m_cursors)
    m_followups, m_db, _ = _make_sweep_followups(multi_dir, now=NOW, projects=m_config.projects)
    m_title, m_body = _insert_filing(m_db, ticket_id="45", comment_id="1005", issue_number=305)
    m_client = _FakeFollowupClient(
        issues={(REPO, 305): _snapshot(number=305, title=m_title, body=m_body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 305), m_body),), OTHER_REPO: ()},
    )
    m_source = LivePollSource(
        m_config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=m_transport,
        clock=lambda: m_now[0],
    )
    try:
        m_source.begin_cycle()
        first_m = m_followups.sweep_if_due(
            m_client, m_client, now=m_now[0], extra_open_tickets=m_source.open_linear_tickets
        )
        assert first_m.complete is False

        for idx in range(2000):
            m_issues[idx]["updatedAt"] = _iso(NOW + 200)
        m_now[0] = m_followups.sweep_schedule().retry_at or (NOW + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS)
        m_source.begin_cycle()
        second_m = m_followups.sweep_if_due(
            m_client, m_client, now=m_now[0], extra_open_tickets=m_source.open_linear_tickets
        )
        assert second_m.complete is False
        assert m_client.closed_issues == []

        m_issues[0]["description"] = f"Depends on: {REPO}#305"
        m_issues[0]["updatedAt"] = _iso(m_now[0] + 60)

        m_now[0] = m_followups.sweep_schedule().retry_at or (m_now[0] + 1800)
        m_source.begin_cycle()
        third_m = m_followups.sweep_if_due(
            m_client, m_client, now=m_now[0], extra_open_tickets=m_source.open_linear_tickets
        )
    finally:
        m_source.close()
    assert third_m.complete is True
    assert third_m.closed == ()
    assert [(d.group.issue_number, d.reason) for d in third_m.preserved] == [
        (305, "incoming-dependency")
    ]
    delta_starts = [cursor for kind, cursor in m_cursors if kind == "delta" and cursor is None]
    assert len(delta_starts) == 2


def _apply_patch_fields(args: Sequence[str], state: dict[str, object]) -> None:
    idx = 0
    while idx < len(args):
        if args[idx] == "-f" and idx + 1 < len(args):
            field = args[idx + 1]
            if field.startswith("state="):
                state["state"] = field.removeprefix("state=")
            elif field.startswith("body="):
                state["body"] = field.removeprefix("body=")
            idx += 2
            continue
        idx += 1


def _tracked_ticket(*, repo: str = REPO, ticket_id: str = "42") -> TrackedTicket:
    factory = FactoryConfig(
        base_branch="main",
        tickets="github",
        builder_harness="claude",
        reviewer_harness="codex",
        rounds_low=1,
        rounds_high=3,
        verify="none",
        ship="merge",
        skills=(),
        followup_from_round=4,
    )
    return TrackedTicket(
        repo=repo,
        ticket_id=ticket_id,
        factory=factory,
        comments=(),
        current_head="a" * 40,
        ci={},
        risk="low",
        pr_number=ticket_id,
        intake_label="factory:ready",
    )


def _mode_ticket(mode: str, label: str | None = None) -> TrackedTicket:
    settings = f"mode: {mode}\n"
    if label:
        settings += f"follow_up:\n  backlog_label: {label}\n"
    context, findings = parse_factory_context(_factory_md("any-failure").replace("review:", settings + "review:"))
    assert context is not None, findings
    return replace(_tracked_ticket(), factory=context.config)


def _record_finding(followups: Followups, ticket: TrackedTicket, number: int) -> None:
    body = (
        f"<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round={number}/3 "
        f"head=abc12345 ac=met verdict=APPROVE risk=high -->\n\n{SAMPLE_FINDING}"
    )
    verdict = Comment(str(1000 + number), "codex-bot", body, STALE_AT)
    with followups.connect() as connection:
        followups.record(connection, ticket, verdict, number)


@pytest.mark.parametrize("label", [None, "Later"])
def test_bootstrap_backlog_filing_append_and_stale_sweep(tmp_path: Path, label: str | None) -> None:
    from tests.test_followup_findings import FollowupActions

    actions = FollowupActions()
    followups, _, port = _make_sweep_followups(tmp_path, now=STALE_AT, actions=actions)
    ticket = _mode_ticket("bootstrap", label)
    for number in (1, 2):
        _record_finding(followups, ticket, number)
        followups.park(ticket)
    assert not port.exceptions
    assert list(actions.issues) == [300]
    title, body, labels = actions.issues[300]
    assert labels == (label or "hardening-backlog",)
    assert len(actions.issue_comments[300]) == 1 and "round 2" in actions.issue_comments[300][0]
    followups.park(_mode_ticket("hardening", label))
    issue = _snapshot(title=title, body=body, labels=(labels[0].upper(),))
    client = _FakeFollowupClient(issues={(REPO, 300): issue})
    result = followups.sweep(client, client, now=NOW + 86400, factory_logins=("factory-bot",))
    assert [decision.reason for decision in result.preserved] == ["backlog-parked"]
    assert not client.closed_issues and not client.posted_comments
    client.issues[REPO, 300] = replace(issue, labels=("factory:ready",))
    selection = followups.select_eligible_followups(client, now=NOW + 86400)
    assert [decision.reason for decision in selection.preserved] == ["promotion-label"]


def test_drain_retry_no_duplicate_issue_or_label(tmp_path: Path) -> None:
    issues: list[dict] = []
    posts: list[str] = []

    def runner(argv: Sequence[str], timeout: float) -> GhResult:
        args = tuple(argv[len(GH) + 1 :])
        if args[0] == "--paginate":
            return GhResult(0, json.dumps(issues if "state=all" in args[1] else []), "")
        if args == ("user",):
            return GhResult(0, '{"login":"factory-bot"}', "")
        if args == (f"repos/{REPO}/labels/later",):
            return GhResult(1, "", "gh: Not Found (HTTP 404)")
        assert args[:2] == ("-X", "POST")
        posts.append(args[2])
        if args[2] == f"repos/{REPO}/issues":
            assert args[-2:] == ("-f", "labels[]=later")
            body = next(field[5:] for field in args if field.startswith("body="))
            issues.append({"number": 300, "user": {"login": "factory-bot"}, "body": body})
            raise SystemExit("lost issue response")
        return GhResult(0, "{}", "")

    actions = GitHubReviewActions(runner=runner)
    followups, db, _ = _make_sweep_followups(tmp_path, actions=actions)
    ticket = _mode_ticket("bootstrap", "later")
    _record_finding(followups, ticket, 1)
    hardening = _mode_ticket("hardening")
    with pytest.raises(SystemExit, match="lost issue response"):
        followups.park(hardening)
    followups.park(hardening)
    assert posts == [f"repos/{REPO}/{path}" for path in ("labels", "issues", "issues/42/comments")]
    assert _filing_statuses(db) == [("42", "1001", 300, "commented")]


def test_f4_rejected_patch_403_then_shared_login_manual_close_never_reconciles(
    tmp_path: Path,
) -> None:
    followups, db_path, _port = _make_sweep_followups(tmp_path, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    state: dict[str, object] = {
        "state": "open",
        "body": body,
        "closed_by": None,
        "comments": [],
        "patches": 0,
    }

    def runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "shared-ops"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            open_list = [] if state["state"] != "open" else [{"number": 300, "body": state["body"]}]
            return GhResult(0, json.dumps(open_list), "")
        if args == (f"repos/{REPO}/issues/300",):
            payload = _issue_json(
                number=300,
                state=str(state["state"]),
                title=title,
                body=str(state["body"]),
                created_at=STALE_AT,
                author="shared-ops",
                author_type="User",
                comments=len(state["comments"]),
            )
            payload["closed_by"] = state["closed_by"]
            return GhResult(0, json.dumps(payload), "")
        if args == ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"):
            return GhResult(0, json.dumps(state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/300/comments"):
            posted_body = args[4].removeprefix("body=")
            state["comments"].append(
                {
                    "id": 47,
                    "user": {"login": "shared-ops", "type": "User"},
                    "body": posted_body,
                    "created_at": _iso(NOW),
                }
            )
            return GhResult(0, json.dumps({"id": 47}), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/300"):
            state["patches"] = int(state["patches"]) + 1
            return GhResult(
                1,
                json.dumps({"message": "Resource not accessible by integration"}),
                "gh: Resource not accessible by integration (HTTP 403)",
            )
        raise AssertionError(f"unexpected gh call: {args}")

    actions = GitHubReviewActions(runner=runner)
    first = followups.sweep_if_due(actions, actions, now=NOW, factory_logins=("shared-ops",))
    assert first.complete is False
    assert first.closed == ()
    assert state["patches"] == 1
    assert state["state"] == "open"

    state["state"] = "closed"
    state["closed_by"] = {"login": "shared-ops", "type": "User"}

    retry_at = followups.sweep_schedule().retry_at
    assert retry_at is not None
    second = followups.sweep_if_due(
        actions, actions, now=retry_at, factory_logins=("shared-ops",)
    )
    assert second.complete is True
    assert second.reconciled == ()
    assert [(d.group.issue_number, d.reason) for d in second.preserved] == [(300, "closed")]
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]


def test_f4_process_exit_before_patch_then_shared_login_manual_close_never_reconciles(
    tmp_path: Path,
) -> None:
    followups, db_path, _port = _make_sweep_followups(tmp_path, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    state: dict[str, object] = {
        "state": "open",
        "body": body,
        "closed_by": None,
        "comments": [],
    }

    def runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "shared-ops"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            open_list = [] if state["state"] != "open" else [{"number": 300, "body": state["body"]}]
            return GhResult(0, json.dumps(open_list), "")
        if args == (f"repos/{REPO}/issues/300",):
            payload = _issue_json(
                number=300,
                state=str(state["state"]),
                title=title,
                body=str(state["body"]),
                created_at=STALE_AT,
                author="shared-ops",
                author_type="User",
                comments=len(state["comments"]),
            )
            payload["closed_by"] = state["closed_by"]
            return GhResult(0, json.dumps(payload), "")
        if args == ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"):
            return GhResult(0, json.dumps(state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/300/comments"):
            posted_body = args[4].removeprefix("body=")
            state["comments"].append(
                {
                    "id": 47,
                    "user": {"login": "shared-ops", "type": "User"},
                    "body": posted_body,
                    "created_at": _iso(NOW),
                }
            )
            return GhResult(0, json.dumps({"id": 47}), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/300"):
            raise SystemExit("process exited before PATCH reached GitHub")
        raise AssertionError(f"unexpected gh call: {args}")

    actions = GitHubReviewActions(runner=runner)
    with pytest.raises(SystemExit, match="before PATCH"):
        followups.sweep(actions, actions, now=NOW, factory_logins=("shared-ops",))

    state["state"] = "closed"
    state["closed_by"] = {"login": "shared-ops", "type": "User"}

    recovered = followups.sweep(actions, actions, now=NOW + 60, factory_logins=("shared-ops",))
    assert recovered.complete is True
    assert recovered.reconciled == ()
    assert [(d.group.issue_number, d.reason) for d in recovered.preserved] == [(300, "closed")]
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]


def test_f4_post_patch_crash_then_reopen_with_ready_preserves_attribution_and_blocks_reuse(
    tmp_path: Path,
) -> None:
    title, body, _ = _followup_payload(pr=42, round_number=4, comment_id="1001")
    state: dict[str, object] = {
        "state": "open",
        "body": body,
        "labels": [],
        "closed_by": None,
        "comments": [],
        "filed_issues": [],
        "added_comments": [],
        "pr_links": [],
        "patches": 0,
    }

    def runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "shared-ops"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            open_list = [] if state["state"] != "open" else [{"number": 300, "body": state["body"]}]
            return GhResult(0, json.dumps(open_list), "")
        if args == (f"repos/{REPO}/issues/300",):
            payload = _issue_json(
                number=300,
                state=str(state["state"]),
                title=title,
                body=str(state["body"]),
                labels=tuple(state["labels"]),
                created_at=STALE_AT,
                author="shared-ops",
                author_type="User",
                comments=len(state["comments"]),
            )
            payload["closed_by"] = state["closed_by"]
            return GhResult(0, json.dumps(payload), "")
        if args == ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"):
            return GhResult(0, json.dumps(state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/300/comments"):
            posted_body = args[4].removeprefix("body=")
            if auto_close_marker(REPO, 300) in posted_body:
                state["comments"].append(
                    {
                        "id": 47,
                        "user": {"login": "shared-ops", "type": "User"},
                        "body": posted_body,
                        "created_at": _iso(NOW),
                    }
                )
                return GhResult(0, json.dumps({"id": 47}), "")
            state["added_comments"].append(posted_body)
            return GhResult(0, json.dumps({"id": 99}), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/300"):
            state["patches"] = int(state["patches"]) + 1
            _apply_patch_fields(args[3:], state)
            state["closed_by"] = {"login": "shared-ops", "type": "User"}
            raise SystemExit("process lost after remote close before DB update")
        if args[:1] == ("--paginate",) and args[1].startswith(f"repos/{REPO}/issues?state=all&"):
            return GhResult(0, json.dumps([]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues"):
            state["filed_issues"].append(args)
            return GhResult(0, json.dumps({"number": 350}), "")
        if args == ("--paginate", f"repos/{REPO}/issues/42/comments?per_page=100"):
            return GhResult(0, json.dumps([]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/42/comments"):
            state["pr_links"].append(args[4].removeprefix("body="))
            return GhResult(0, json.dumps({"id": 200}), "")
        raise AssertionError(f"unexpected gh call: {args}")

    actions = GitHubReviewActions(runner=runner)
    followups, db_path, _port = _make_sweep_followups(tmp_path, now=NOW, actions=actions)
    _insert_filing(db_path, ticket_id="42", comment_id="1001", title=title, body=body, issue_number=300)

    with pytest.raises(SystemExit, match="after remote close"):
        followups.sweep(actions, actions, now=NOW, factory_logins=("shared-ops",))
    assert state["state"] == "closed"
    assert state["patches"] == 1
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]

    state["state"] = "open"
    state["labels"] = ["factory:ready"]

    recovered = followups.sweep(actions, actions, now=NOW + 60, factory_logins=("shared-ops",))
    assert recovered.complete is True
    assert recovered.closed == ()
    assert recovered.reconciled == (FollowupCloseOutcome(REPO, 300, "reconciled", 1),)
    assert state["state"] == "open"
    assert state["patches"] == 1
    assert _filing_statuses(db_path) == [("42", "1001", 300, "auto_closed")]

    state["labels"] = []
    ticket = _tracked_ticket(repo=REPO, ticket_id="42")
    verdict = Comment(
        id="1002",
        author="codex-bot",
        body=(
            "<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round=5/5 "
            "head=abc12345 ac=met verdict=APPROVE risk=low -->\n\n"
            "1. [follow-up] Fresh finding after reopen.\n"
        ),
        created_at=NOW + 120,
        url=f"https://github.com/{REPO}/pull/42#issuecomment-1002",
    )
    with sqlite3.connect(db_path) as connection:
        followups.record(connection, ticket, verdict, 5)
        connection.commit()
    followups.park(ticket)

    assert state["added_comments"] == []
    assert len(state["filed_issues"]) == 1
    assert _filing_statuses(db_path) == [
        ("42", "1001", 300, "auto_closed"),
        ("42", "1002", 350, "commented"),
    ]


def test_f8_dependency_added_between_resumed_delta_pages_blocks_close(tmp_path: Path) -> None:
    config = _linear_sweep_config(tmp_path)
    now = [NOW]
    issues: list[dict[str, object]] = [
        {"identifier": f"ENG-{idx}", "description": "", "updatedAt": _iso(NOW - 3600)}
        for idx in range(1, 2002)
    ]
    delta_requests: list[str | None] = []
    mutated = [False]
    base_transport = _scripted_linear_inventory_transport(issues, cursors_seen=[])

    def transport(url: str, headers: object, body: bytes, timeout: float) -> HTTPResult:
        payload = json.loads(body.decode("utf-8"))
        variables = payload["variables"]
        is_delta = "updatedSince" in variables
        after = variables.get("after")
        if is_delta:
            delta_requests.append(after)
        response = base_transport(url, headers, body, timeout)
        if is_delta and after is None and not mutated[0]:
            mutated[0] = True
            issues[0]["description"] = f"Depends on: {REPO}#300"
            issues[0]["updatedAt"] = _iso(now[0] + 1)
        return response

    followups, db_path, _port = _make_sweep_followups(tmp_path, now=NOW, projects=config.projects)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client = _FakeFollowupClient(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body),), OTHER_REPO: ()},
    )

    first_source = LivePollSource(
        config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=transport,
        clock=lambda: now[0],
    )
    try:
        first_source.begin_cycle()
        first = followups.sweep_if_due(
            client, client, now=now[0], extra_open_tickets=first_source.open_linear_tickets
        )
    finally:
        first_source.close()
    assert first.complete is False
    assert client.closed_issues == []

    for idx in range(101):
        issues[idx]["updatedAt"] = _iso(NOW + 200)

    retry_at = followups.sweep_schedule().retry_at
    assert retry_at is not None
    now[0] = retry_at

    second_source = LivePollSource(
        config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=transport,
        clock=lambda: now[0],
    )
    try:
        second_source.begin_cycle()
        second = followups.sweep_if_due(
            client, client, now=now[0], extra_open_tickets=second_source.open_linear_tickets
        )
    finally:
        second_source.close()

    assert second.complete is True
    assert client.closed_issues == []
    assert [(d.group.issue_number, d.reason) for d in second.preserved] == [
        (300, "incoming-dependency")
    ]
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]
    assert delta_requests.count(None) >= 2


def test_f8_dependency_added_between_fresh_multipage_scan_pages_under_60s_blocks_close(
    tmp_path: Path,
) -> None:
    config = _linear_sweep_config(tmp_path)
    now = [NOW]
    issues: list[dict[str, object]] = [
        {"identifier": f"ENG-{idx}", "description": "", "updatedAt": _iso(NOW - 3600)}
        for idx in range(1, 102)
    ]
    mutated = [False]
    base_transport = _scripted_linear_inventory_transport(issues, cursors_seen=[])

    def transport(url: str, headers: object, body: bytes, timeout: float) -> HTTPResult:
        payload = json.loads(body.decode("utf-8"))
        variables = payload["variables"]
        is_delta = "updatedSince" in variables
        after = variables.get("after")
        response = base_transport(url, headers, body, timeout)
        if not is_delta and after is None and not mutated[0]:
            mutated[0] = True
            now[0] += 1.0
            issues[0]["description"] = f"Depends on: {REPO}#300"
            issues[0]["updatedAt"] = _iso(now[0])
        return response

    followups, db_path, _port = _make_sweep_followups(tmp_path, now=NOW, projects=config.projects)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client = _FakeFollowupClient(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body),), OTHER_REPO: ()},
    )
    source = LivePollSource(
        config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=transport,
        clock=lambda: now[0],
    )
    try:
        source.begin_cycle()
        result = followups.sweep_if_due(
            client, client, now=now[0], extra_open_tickets=source.open_linear_tickets
        )
    finally:
        source.close()

    assert result.complete is True
    assert client.closed_issues == []
    assert [(d.group.issue_number, d.reason) for d in result.preserved] == [
        (300, "incoming-dependency")
    ]
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]


def test_auto_close_body_marker_helpers_refuse_truncation_over_body_limit() -> None:
    marker = auto_close_body_marker("Owner/Repo", 300, "47")
    assert marker == "<!-- orch-followup-autoclosed repo=owner/repo issue=300 notice=47 -->"
    for bad_id in ("", "   ", "47 48", "47 -->", "id/1"):
        with pytest.raises(ValueError):
            auto_close_body_marker(REPO, 300, bad_id)

    mixed_body = (
        f"> {marker}\n"
        f"{auto_close_body_marker(OTHER_REPO, 300, '10')}\n"
        f"{auto_close_body_marker(REPO, 301, '11')}\n"
        f"  {marker}  \n"
        f"{auto_close_body_marker(REPO, 300, '99')}\n"
        f"{marker}\n"
    )
    assert auto_close_body_notice_ids(mixed_body, REPO, 300) == ("47", "99")
    assert has_auto_close_body_marker(mixed_body, REPO, 300) is True
    assert has_auto_close_body_marker(f"> {marker}", REPO, 300) is False

    _title, short_body, _ = _followup_payload(pr=42, round_number=4, comment_id="1001")
    stamped = with_auto_close_body_marker(short_body, REPO, 300, "47")
    assert stamped.endswith(marker)
    assert with_auto_close_body_marker(stamped, REPO, 300, "47") == stamped

    exact_body = "x" * (ISSUE_BODY_LIMIT - len(marker) - 2)
    assert can_fit_auto_close_body_marker(exact_body, REPO, 300, "47") is True
    exact_stamped = with_auto_close_body_marker(exact_body, REPO, 300, "47")
    assert len(exact_stamped) == ISSUE_BODY_LIMIT
    assert exact_stamped == f"{exact_body}\n\n{marker}"
    assert with_auto_close_body_marker(exact_stamped, REPO, 300, "47") == exact_stamped

    one_over_body = "x" * (ISSUE_BODY_LIMIT - len(marker) - 1)
    huge_finding = "1. [follow-up] " + ("lib/a.py:1 detail line\n" * 4000)
    _huge_title, huge_body = followup_issue(
        REPO, 42, 4, f"https://github.com/{REPO}/pull/42#issuecomment-1001", "1001", (huge_finding,), "low"
    )
    assert len(huge_body) <= ISSUE_BODY_LIMIT
    for raw_body in (
        one_over_body,
        huge_body,
        ("x" * (ISSUE_BODY_LIMIT - len("<!-- orch-followup verdict=1001 -->") - 2))
        + "\n\n<!-- orch-followup verdict=1001 -->",
    ):
        assert can_fit_auto_close_body_marker(raw_body, REPO, 300, "47") is False
        with pytest.raises(AutoCloseBodyLimitError):
            with_auto_close_body_marker(raw_body, REPO, 300, "47")

    assert AUTO_CLOSE_PREFLIGHT_NOTICE_ID == str(2**64 - 1)
    preflight_marker = auto_close_body_marker(REPO, 300, AUTO_CLOSE_PREFLIGHT_NOTICE_ID)
    preflight_exact = "x" * (ISSUE_BODY_LIMIT - len(preflight_marker) - 2)
    preflight_over = "x" * (ISSUE_BODY_LIMIT - len(preflight_marker) - 1)
    literal_placeholder_over = (
        f"{preflight_marker}\n" + ("x" * (ISSUE_BODY_LIMIT - len(preflight_marker) - 1))
    )
    assert can_fit_auto_close_body_marker(preflight_exact, REPO, 300) is True
    assert can_fit_auto_close_body_marker(preflight_over, REPO, 300) is False
    assert can_fit_auto_close_body_marker(literal_placeholder_over, REPO, 300) is False


def test_f4_pre_recovery_reuse_blocked_and_plain_reopen_reconciles_without_reclosing(
    tmp_path: Path,
) -> None:
    pre_dir = tmp_path / "pre-recovery-reuse"
    pre_dir.mkdir()
    title, body, _ = _followup_payload(pr=42, round_number=4, comment_id="1001")
    state: dict[str, object] = {
        "state": "open",
        "body": body,
        "labels": [],
        "closed_by": None,
        "comments": [],
        "filed_issues": [],
        "added_comments": [],
        "pr_links": [],
        "patches": 0,
    }

    def runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "shared-ops"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            open_list = [] if state["state"] != "open" else [{"number": 300, "body": state["body"]}]
            return GhResult(0, json.dumps(open_list), "")
        if args == (f"repos/{REPO}/issues/300",):
            payload = _issue_json(
                number=300,
                state=str(state["state"]),
                title=title,
                body=str(state["body"]),
                labels=tuple(state["labels"]),
                created_at=STALE_AT,
                author="shared-ops",
                author_type="User",
                comments=len(state["comments"]),
            )
            payload["closed_by"] = state["closed_by"]
            return GhResult(0, json.dumps(payload), "")
        if args == ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"):
            return GhResult(0, json.dumps(state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/300/comments"):
            posted_body = args[4].removeprefix("body=")
            if auto_close_marker(REPO, 300) in posted_body:
                state["comments"].append(
                    {
                        "id": 47,
                        "user": {"login": "shared-ops", "type": "User"},
                        "body": posted_body,
                        "created_at": _iso(NOW),
                    }
                )
                return GhResult(0, json.dumps({"id": 47}), "")
            state["added_comments"].append(posted_body)
            return GhResult(0, json.dumps({"id": 99}), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/300"):
            state["patches"] = int(state["patches"]) + 1
            _apply_patch_fields(args[3:], state)
            state["closed_by"] = {"login": "shared-ops", "type": "User"}
            raise SystemExit("process lost after remote close")
        if args[:1] == ("--paginate",) and args[1].startswith(f"repos/{REPO}/issues?state=all&"):
            return GhResult(0, json.dumps([]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues"):
            state["filed_issues"].append(args)
            return GhResult(0, json.dumps({"number": 350}), "")
        if args == ("--paginate", f"repos/{REPO}/issues/42/comments?per_page=100"):
            return GhResult(0, json.dumps([]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/42/comments"):
            state["pr_links"].append(args[4].removeprefix("body="))
            return GhResult(0, json.dumps({"id": 200}), "")
        raise AssertionError(f"unexpected gh call: {args}")

    actions = GitHubReviewActions(runner=runner)
    followups, db_path, _port = _make_sweep_followups(pre_dir, now=NOW, actions=actions)
    _insert_filing(db_path, ticket_id="42", comment_id="1001", title=title, body=body, issue_number=300)

    with pytest.raises(SystemExit, match="after remote close"):
        followups.sweep(actions, actions, now=NOW, factory_logins=("shared-ops",))
    assert state["state"] == "closed"
    assert has_auto_close_body_marker(str(state["body"]), REPO, 300) is True
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]

    state["state"] = "open"
    state["labels"] = []
    ticket = _tracked_ticket(repo=REPO, ticket_id="42")
    assert actions.open_issue_labels(ticket, 300) is None

    verdict = Comment(
        id="1002",
        author="codex-bot",
        body=(
            "<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round=5/5 "
            "head=abc12345 ac=met verdict=APPROVE risk=low -->\n\n"
            "1. [follow-up] Finding before recovery sweep.\n"
        ),
        created_at=NOW + 30,
        url=f"https://github.com/{REPO}/pull/42#issuecomment-1002",
    )
    with sqlite3.connect(db_path) as connection:
        followups.record(connection, ticket, verdict, 5)
        connection.commit()
    followups.park(ticket)

    assert state["added_comments"] == []
    assert len(state["filed_issues"]) == 1
    assert _filing_statuses(db_path) == [
        ("42", "1001", 300, "commented"),
        ("42", "1002", 350, "commented"),
    ]

    plain_dir = tmp_path / "plain-reopen"
    plain_dir.mkdir()
    p_title, p_body, _ = _followup_payload(pr=43, round_number=4, comment_id="2001")
    p_state: dict[str, object] = {
        "state": "open",
        "body": p_body,
        "labels": [],
        "closed_by": None,
        "comments": [],
        "patches": 0,
    }

    def plain_runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "shared-ops"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            open_list = (
                [] if p_state["state"] != "open" else [{"number": 301, "body": p_state["body"]}]
            )
            return GhResult(0, json.dumps(open_list), "")
        if args == (f"repos/{REPO}/issues/301",):
            payload = _issue_json(
                number=301,
                state=str(p_state["state"]),
                title=p_title,
                body=str(p_state["body"]),
                labels=tuple(p_state["labels"]),
                created_at=STALE_AT,
                author="shared-ops",
                author_type="User",
                comments=len(p_state["comments"]),
            )
            payload["closed_by"] = p_state["closed_by"]
            return GhResult(0, json.dumps(payload), "")
        if args == ("--paginate", f"repos/{REPO}/issues/301/comments?per_page=100"):
            return GhResult(0, json.dumps(p_state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/301/comments"):
            posted_body = args[4].removeprefix("body=")
            p_state["comments"].append(
                {
                    "id": 58,
                    "user": {"login": "shared-ops", "type": "User"},
                    "body": posted_body,
                    "created_at": _iso(NOW),
                }
            )
            return GhResult(0, json.dumps({"id": 58}), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/301"):
            p_state["patches"] = int(p_state["patches"]) + 1
            _apply_patch_fields(args[3:], p_state)
            p_state["closed_by"] = {"login": "shared-ops", "type": "User"}
            raise SystemExit("process lost after remote close")
        raise AssertionError(f"unexpected gh call: {args}")

    p_actions = GitHubReviewActions(runner=plain_runner)
    p_followups, p_db, _ = _make_sweep_followups(plain_dir, now=NOW, actions=p_actions)
    _insert_filing(
        p_db, ticket_id="43", comment_id="2001", title=p_title, body=p_body, issue_number=301
    )

    with pytest.raises(SystemExit, match="after remote close"):
        p_followups.sweep(p_actions, p_actions, now=NOW, factory_logins=("shared-ops",))
    p_state["state"] = "open"
    p_state["labels"] = []

    recovered = p_followups.sweep(
        p_actions, p_actions, now=NOW + 60, factory_logins=("shared-ops",)
    )
    assert recovered.complete is True
    assert recovered.closed == ()
    assert recovered.reconciled == (FollowupCloseOutcome(REPO, 301, "reconciled", 1),)
    assert p_state["state"] == "open"
    assert p_state["patches"] == 1
    assert _filing_statuses(p_db) == [("43", "2001", 301, "auto_closed")]


def test_f8_multipage_delta_non_convergence_fails_closed_and_clears_checkpoint(
    tmp_path: Path,
) -> None:
    config = _linear_sweep_config(tmp_path)
    now = [NOW]
    issues: list[dict[str, object]] = [
        {"identifier": f"ENG-{idx}", "description": "", "updatedAt": _iso(NOW)}
        for idx in range(1, 102)
    ]
    base_transport = _scripted_linear_inventory_transport(issues, cursors_seen=[])
    churn_active = [True]
    round_edits = [0]

    def transport(url: str, headers: object, body: bytes, timeout: float) -> HTTPResult:
        payload = json.loads(body.decode("utf-8"))
        variables = payload["variables"]
        is_delta = "updatedSince" in variables
        after = variables.get("after")
        if is_delta and after is None and churn_active[0]:
            round_edits[0] += 1
            issues[0]["description"] = f"edit {round_edits[0]}"
            issues[0]["updatedAt"] = _iso(now[0])
        return base_transport(url, headers, body, timeout)

    followups, db_path, _port = _make_sweep_followups(tmp_path, now=NOW, projects=config.projects)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    client = _FakeFollowupClient(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), body),), OTHER_REPO: ()},
    )
    source = LivePollSource(
        config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=transport,
        clock=lambda: now[0],
    )
    try:
        source.begin_cycle()
        failed = followups.sweep_if_due(
            client, client, now=now[0], extra_open_tickets=source.open_linear_tickets
        )
        assert failed.complete is False
        assert failed.closed == ()
        assert client.closed_issues == []
        assert followups.linear_inventory_store().load() is None
        assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]

        churn_active[0] = False
        retry_at = followups.sweep_schedule().retry_at
        assert retry_at is not None
        now[0] = retry_at
        source.begin_cycle()
        recovered = followups.sweep_if_due(
            client, client, now=now[0], extra_open_tickets=source.open_linear_tickets
        )
    finally:
        source.close()

    assert recovered.complete is True
    assert recovered.closed == (FollowupCloseOutcome(REPO, 300, "closed", 1),)
    assert _filing_statuses(db_path) == [("42", "1001", 300, "auto_closed")]


def test_f8_edit_between_round_two_multipage_delta_pages_never_closes_resumed_or_fresh(
    tmp_path: Path,
) -> None:
    resumed_dir = tmp_path / "resumed-2001"
    resumed_dir.mkdir()
    r_config = _linear_sweep_config(resumed_dir)
    r_now = [NOW]
    r_issues: list[dict[str, object]] = [
        {"identifier": f"ENG-{idx}", "description": "", "updatedAt": _iso(NOW - 3600)}
        for idx in range(1, 2002)
    ]
    r_delta_starts = [0]
    r_mutated = [False]
    r_base = _scripted_linear_inventory_transport(r_issues, cursors_seen=[])

    def r_transport(url: str, headers: object, body: bytes, timeout: float) -> HTTPResult:
        payload = json.loads(body.decode("utf-8"))
        variables = payload["variables"]
        is_delta = "updatedSince" in variables
        after = variables.get("after")
        if is_delta and after is None:
            r_delta_starts[0] += 1
        response = r_base(url, headers, body, timeout)
        if is_delta and after is None and r_delta_starts[0] == 2 and not r_mutated[0]:
            r_mutated[0] = True
            r_issues[0]["description"] = f"Depends on: {REPO}#300"
            r_issues[0]["updatedAt"] = _iso(r_now[0] + 1)
        return response

    r_followups, r_db, _ = _make_sweep_followups(resumed_dir, now=NOW, projects=r_config.projects)
    r_title, r_body = _insert_filing(r_db, ticket_id="42", comment_id="1001", issue_number=300)
    r_client = _FakeFollowupClient(
        issues={(REPO, 300): _snapshot(number=300, title=r_title, body=r_body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), r_body),), OTHER_REPO: ()},
    )

    first_source = LivePollSource(
        r_config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=r_transport,
        clock=lambda: r_now[0],
    )
    try:
        first_source.begin_cycle()
        r_first = r_followups.sweep_if_due(
            r_client, r_client, now=r_now[0], extra_open_tickets=first_source.open_linear_tickets
        )
    finally:
        first_source.close()
    assert r_first.complete is False
    assert r_client.closed_issues == []

    retry_at = r_followups.sweep_schedule().retry_at
    assert retry_at is not None
    r_now[0] = retry_at
    for idx in range(101):
        r_issues[idx]["updatedAt"] = _iso(retry_at - 60)

    second_source = LivePollSource(
        r_config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=r_transport,
        clock=lambda: r_now[0],
    )
    try:
        second_source.begin_cycle()
        r_second = r_followups.sweep_if_due(
            r_client, r_client, now=r_now[0], extra_open_tickets=second_source.open_linear_tickets
        )
    finally:
        second_source.close()
    assert r_mutated[0] is True
    assert r_second.complete is False
    assert r_second.closed == ()
    assert r_client.closed_issues == []
    assert _filing_statuses(r_db) == [("42", "1001", 300, "commented")]

    r_recovered = r_second
    for _ in range(5):
        if r_recovered.complete:
            break
        next_retry = r_followups.sweep_schedule().retry_at
        assert next_retry is not None
        r_now[0] = next_retry
        retry_source = LivePollSource(
            r_config,
            environ={"LINEAR_KEY": "test-secret"},
            linear_transport=r_transport,
            clock=lambda: r_now[0],
        )
        try:
            retry_source.begin_cycle()
            r_recovered = r_followups.sweep_if_due(
                r_client,
                r_client,
                now=r_now[0],
                extra_open_tickets=retry_source.open_linear_tickets,
            )
        finally:
            retry_source.close()
    assert r_recovered.complete is True
    assert r_recovered.closed == ()
    assert r_client.closed_issues == []
    assert [(d.group.issue_number, d.reason) for d in r_recovered.preserved] == [
        (300, "incoming-dependency")
    ]
    assert _filing_statuses(r_db) == [("42", "1001", 300, "commented")]

    fresh_dir = tmp_path / "fresh-101"
    fresh_dir.mkdir()
    f_config = _linear_sweep_config(fresh_dir)
    f_now = [NOW]
    f_issues: list[dict[str, object]] = [
        {"identifier": f"ENG-{idx}", "description": "", "updatedAt": _iso(NOW - 60)}
        for idx in range(1, 102)
    ]
    f_delta_starts = [0]
    f_mutated = [False]
    f_base = _scripted_linear_inventory_transport(f_issues, cursors_seen=[])

    def f_transport(url: str, headers: object, body: bytes, timeout: float) -> HTTPResult:
        payload = json.loads(body.decode("utf-8"))
        variables = payload["variables"]
        is_delta = "updatedSince" in variables
        after = variables.get("after")
        if is_delta and after is None:
            f_delta_starts[0] += 1
        response = f_base(url, headers, body, timeout)
        if is_delta and after is None and f_delta_starts[0] == 2 and not f_mutated[0]:
            f_mutated[0] = True
            f_issues[0]["description"] = f"Depends on: {REPO}#300"
            f_issues[0]["updatedAt"] = _iso(f_now[0] + 1)
        return response

    f_followups, f_db, _ = _make_sweep_followups(fresh_dir, now=NOW, projects=f_config.projects)
    f_title, f_body = _insert_filing(f_db, ticket_id="42", comment_id="1001", issue_number=300)
    f_client = _FakeFollowupClient(
        issues={(REPO, 300): _snapshot(number=300, title=f_title, body=f_body, created_at=STALE_AT)},
        open_tickets={REPO: (OpenTicketRef(github_ref(REPO, 300), f_body),), OTHER_REPO: ()},
    )
    f_source = LivePollSource(
        f_config,
        environ={"LINEAR_KEY": "test-secret"},
        linear_transport=f_transport,
        clock=lambda: f_now[0],
    )
    try:
        f_source.begin_cycle()
        f_first = f_followups.sweep_if_due(
            f_client, f_client, now=f_now[0], extra_open_tickets=f_source.open_linear_tickets
        )
        assert f_mutated[0] is True
        assert f_first.complete is False
        assert f_first.closed == ()
        assert f_client.closed_issues == []
        assert _filing_statuses(f_db) == [("42", "1001", 300, "commented")]

        f_retry_at = f_followups.sweep_schedule().retry_at
        assert f_retry_at is not None
        f_now[0] = f_retry_at
        f_source.begin_cycle()
        f_recovered = f_followups.sweep_if_due(
            f_client, f_client, now=f_now[0], extra_open_tickets=f_source.open_linear_tickets
        )
    finally:
        f_source.close()
    assert f_recovered.complete is True
    assert f_recovered.closed == ()
    assert f_client.closed_issues == []
    assert [(d.group.issue_number, d.reason) for d in f_recovered.preserved] == [
        (300, "incoming-dependency")
    ]
    assert _filing_statuses(f_db) == [("42", "1001", 300, "commented")]


def test_f12_full_size_issue_defers_without_truncating_content_or_posting_notice(
    tmp_path: Path,
) -> None:
    full_dir = tmp_path / "full-size"
    full_dir.mkdir()
    url = f"https://github.com/{REPO}/pull/42#issuecomment-1001"
    probe_finding = "1. [follow-up] Important restoration instruction  KEEP THIS"
    _, probe_body = followup_issue(REPO, 42, 4, url, "1001", (probe_finding,), "low")
    pad = ISSUE_BODY_LIMIT - len(probe_body)
    finding = f"1. [follow-up] Important restoration instruction {'x' * pad} KEEP THIS"
    title, body = followup_issue(REPO, 42, 4, url, "1001", (finding,), "low")
    assert len(body) == ISSUE_BODY_LIMIT
    assert "Important restoration instruction" in body
    assert "KEEP THIS" in body
    assert "cut to fit GitHub's issue size limit" not in body

    state: dict[str, object] = {
        "state": "open",
        "body": body,
        "labels": [],
        "closed_by": None,
        "comments": [],
        "patches": 0,
    }

    def runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "shared-ops"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            open_list = [] if state["state"] != "open" else [{"number": 300, "body": state["body"]}]
            return GhResult(0, json.dumps(open_list), "")
        if args == (f"repos/{REPO}/issues/300",):
            payload = _issue_json(
                number=300,
                state=str(state["state"]),
                title=title,
                body=str(state["body"]),
                labels=tuple(state["labels"]),
                created_at=STALE_AT,
                author="shared-ops",
                author_type="User",
                comments=len(state["comments"]),
            )
            payload["closed_by"] = state["closed_by"]
            return GhResult(0, json.dumps(payload), "")
        if args == ("--paginate", f"repos/{REPO}/issues/300/comments?per_page=100"):
            return GhResult(0, json.dumps(state["comments"]), "")
        if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/300/comments"):
            posted_body = args[4].removeprefix("body=")
            state["comments"].append(
                {
                    "id": 47,
                    "user": {"login": "shared-ops", "type": "User"},
                    "body": posted_body,
                    "created_at": _iso(NOW),
                }
            )
            return GhResult(0, json.dumps({"id": 47}), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/300"):
            state["patches"] = int(state["patches"]) + 1
            _apply_patch_fields(args[3:], state)
            state["closed_by"] = {"login": "shared-ops", "type": "User"}
            return GhResult(0, json.dumps({"state": state["state"]}), "")
        raise AssertionError(f"unexpected gh call: {args}")

    actions = GitHubReviewActions(runner=runner)
    followups, db_path, _ = _make_sweep_followups(full_dir, now=NOW, actions=actions)
    _insert_filing(db_path, ticket_id="42", comment_id="1001", title=title, body=body, issue_number=300)

    result = followups.sweep(actions, actions, now=NOW, factory_logins=("shared-ops",))
    assert result.complete is True
    assert result.closed == ()
    assert result.deferred == ()
    assert [(d.group.issue_number, d.reason) for d in result.preserved] == [
        (300, "body-too-large")
    ]
    assert state["patches"] == 0
    assert state["comments"] == []
    assert state["state"] == "open"
    assert state["body"] == body
    assert len(str(state["body"])) == ISSUE_BODY_LIMIT
    assert "Important restoration instruction" in str(state["body"])
    assert "KEEP THIS" in str(state["body"])
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]

    existing_dir = tmp_path / "existing-notice-over-limit"
    existing_dir.mkdir()
    real_notice_id = "1234567890"
    real_marker = auto_close_body_marker(REPO, 301, real_notice_id)
    e_url = f"https://github.com/{REPO}/pull/43#issuecomment-1002"
    _, e_probe = followup_issue(REPO, 43, 4, e_url, "1002", (probe_finding,), "low")
    target_len = ISSUE_BODY_LIMIT - len(real_marker) - 1
    e_pad = target_len - len(e_probe)
    e_finding = f"1. [follow-up] Important restoration instruction {'y' * e_pad} KEEP THIS"
    e_title, e_body = followup_issue(REPO, 43, 4, e_url, "1002", (e_finding,), "low")
    assert len(e_body) == target_len
    assert len(e_body) + 2 + len(real_marker) == ISSUE_BODY_LIMIT + 1

    e_state: dict[str, object] = {
        "state": "open",
        "body": e_body,
        "labels": [],
        "closed_by": None,
        "comments": [
            {
                "id": int(real_notice_id),
                "user": {"login": "shared-ops", "type": "User"},
                "body": auto_close_comment(REPO, 301),
                "created_at": _iso(NOW - 30),
            }
        ],
        "patches": 0,
    }

    def e_runner(argv: Sequence[str], timeout: float) -> GhResult:
        assert timeout > 0
        args = tuple(argv[len(GH) + 1 :])
        if args == ("user",):
            return GhResult(0, json.dumps({"login": "shared-ops"}), "")
        if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
            open_list = [] if e_state["state"] != "open" else [{"number": 301, "body": e_state["body"]}]
            return GhResult(0, json.dumps(open_list), "")
        if args == (f"repos/{REPO}/issues/301",):
            payload = _issue_json(
                number=301,
                state=str(e_state["state"]),
                title=e_title,
                body=str(e_state["body"]),
                labels=tuple(e_state["labels"]),
                created_at=STALE_AT,
                author="shared-ops",
                author_type="User",
                comments=len(e_state["comments"]),
            )
            payload["closed_by"] = e_state["closed_by"]
            return GhResult(0, json.dumps(payload), "")
        if args == ("--paginate", f"repos/{REPO}/issues/301/comments?per_page=100"):
            return GhResult(0, json.dumps(e_state["comments"]), "")
        if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/301"):
            e_state["patches"] = int(e_state["patches"]) + 1
            _apply_patch_fields(args[3:], e_state)
            return GhResult(0, json.dumps({"state": e_state["state"]}), "")
        raise AssertionError(f"unexpected gh call: {args}")

    e_actions = GitHubReviewActions(runner=e_runner)
    e_followups, e_db, _ = _make_sweep_followups(existing_dir, now=NOW, actions=e_actions)
    _insert_filing(
        e_db, ticket_id="43", comment_id="1002", title=e_title, body=e_body, issue_number=301
    )

    e_result = e_followups.sweep(e_actions, e_actions, now=NOW, factory_logins=("shared-ops",))
    assert e_result.complete is True
    assert e_result.closed == ()
    assert e_result.deferred == ()
    assert [(d.group.issue_number, d.reason) for d in e_result.preserved] == [
        (301, "body-too-large")
    ]
    assert e_state["patches"] == 0
    assert e_state["state"] == "open"
    assert e_state["body"] == e_body
    assert _filing_statuses(e_db) == [("43", "1002", 301, "commented")]


def test_f12_maintainer_body_edit_during_final_comment_read_defers_and_preserves_edit(
    tmp_path: Path,
) -> None:
    class _HookedFollowupClient(_FakeFollowupClient):
        def __init__(self, **kwargs: object) -> None:
            super().__init__(**kwargs)
            self.on_comment_read: dict[tuple[str, int], list[object]] = {}

        def list_followup_comments(self, repo: str, number: int) -> tuple[FollowupIssueComment, ...]:
            result = super().list_followup_comments(repo, number)
            hooks = self.on_comment_read.get((repo.lower(), number))
            if hooks:
                hook = hooks.pop(0)
                if callable(hook):
                    hook()
            return result

    fresh_dir = tmp_path / "fresh-notice"
    fresh_dir.mkdir()
    followups, db_path, _ = _make_sweep_followups(fresh_dir, now=NOW)
    title, body = _insert_filing(db_path, ticket_id="42", comment_id="1001", issue_number=300)
    edit_note = "\n\nMaintainer correction: keep this restoration context."
    client = _HookedFollowupClient(
        issues={(REPO, 300): _snapshot(number=300, title=title, body=body, created_at=STALE_AT, comment_count=0)},
    )

    def edit_body_fresh() -> None:
        snap = client.issues[(REPO, 300)]
        assert isinstance(snap, FollowupIssueSnapshot)
        client.issues[(REPO, 300)] = replace(snap, body=snap.body + edit_note)

    client.on_comment_read[(REPO, 300)] = [None, None, edit_body_fresh]
    first = followups.sweep(client, client, now=NOW)
    assert first.closed == ()
    assert first.complete is False
    assert [(d.issue_number, d.reason) for d in first.deferred] == [(300, "body-changed")]
    assert client.closed_issues == []
    assert isinstance(client.issues[(REPO, 300)], FollowupIssueSnapshot)
    assert client.issues[(REPO, 300)].state == "open"
    assert edit_note in client.issues[(REPO, 300)].body
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]

    second = followups.sweep(client, client, now=NOW + 60)
    assert second.complete is True
    assert second.closed == (FollowupCloseOutcome(REPO, 300, "closed", 1),)
    assert client.issues[(REPO, 300)].state == "closed"
    assert edit_note in client.issues[(REPO, 300)].body
    assert has_auto_close_body_marker(client.issues[(REPO, 300)].body, REPO, 300) is True
    assert _filing_statuses(db_path) == [("42", "1001", 300, "auto_closed")]

    retry_dir = tmp_path / "existing-notice"
    retry_dir.mkdir()
    r_followups, r_db, _ = _make_sweep_followups(retry_dir, now=NOW)
    r_title, r_body = _insert_filing(r_db, ticket_id="43", comment_id="1002", issue_number=301)
    retry_note = "\n\nMaintainer retry correction: preserve during existing-notice close."
    existing_notice = FollowupIssueComment(
        id="77",
        author="factory-bot",
        author_type="User",
        body=auto_close_comment(REPO, 301),
        created_at=NOW - 30,
    )
    r_client = _HookedFollowupClient(
        issues={
            (REPO, 301): _snapshot(
                number=301, title=r_title, body=r_body, created_at=STALE_AT, comment_count=1
            )
        },
        comments={(REPO, 301): (existing_notice,)},
    )

    def edit_body_retry() -> None:
        snap = r_client.issues[(REPO, 301)]
        assert isinstance(snap, FollowupIssueSnapshot)
        r_client.issues[(REPO, 301)] = replace(snap, body=snap.body + retry_note)

    r_client.on_comment_read[(REPO, 301)] = [None, edit_body_retry]
    r_first = r_followups.sweep(r_client, r_client, now=NOW)
    assert r_first.closed == ()
    assert r_first.complete is False
    assert [(d.issue_number, d.reason) for d in r_first.deferred] == [(301, "body-changed")]
    assert r_client.closed_issues == []
    assert isinstance(r_client.issues[(REPO, 301)], FollowupIssueSnapshot)
    assert r_client.issues[(REPO, 301)].state == "open"
    assert retry_note in r_client.issues[(REPO, 301)].body
    assert _filing_statuses(r_db) == [("43", "1002", 301, "commented")]

    r_second = r_followups.sweep(r_client, r_client, now=NOW + 60)
    assert r_second.complete is True
    assert r_second.closed == (FollowupCloseOutcome(REPO, 301, "closed", 1),)
    assert r_client.issues[(REPO, 301)].state == "closed"
    assert retry_note in r_client.issues[(REPO, 301)].body
    assert has_auto_close_body_marker(r_client.issues[(REPO, 301)].body, REPO, 301) is True
    assert _filing_statuses(r_db) == [("43", "1002", 301, "auto_closed")]

    manual_dir = tmp_path / "manual-close"
    manual_dir.mkdir()
    m_followups, m_db, _ = _make_sweep_followups(manual_dir, now=NOW)
    m_title, m_body = _insert_filing(m_db, ticket_id="44", comment_id="1003", issue_number=302)
    m_client = _HookedFollowupClient(
        issues={
            (REPO, 302): _snapshot(
                number=302, title=m_title, body=m_body, created_at=STALE_AT, comment_count=0
            )
        },
    )

    def manual_close() -> None:
        snap = m_client.issues[(REPO, 302)]
        assert isinstance(snap, FollowupIssueSnapshot)
        m_client.issues[(REPO, 302)] = replace(
            snap, state="closed", closed_by="maintainer", closed_by_type="User"
        )

    m_client.on_comment_read[(REPO, 302)] = [None, None, manual_close]
    m_result = m_followups.sweep(m_client, m_client, now=NOW)
    assert m_result.closed == ()
    assert m_result.reconciled == ()
    assert m_client.closed_issues == []
    assert [(d.group.issue_number, d.reason) for d in m_result.preserved] == [(302, "closed")]
    assert _filing_statuses(m_db) == [("44", "1003", 302, "commented")]


def _sized_followup_issue(
    *,
    pr: int,
    comment_id: str,
    target_len: int,
    marker_text: str = "KEEP THIS",
) -> tuple[str, str]:
    url = f"https://github.com/{REPO}/pull/{pr}#issuecomment-{comment_id}"
    probe_finding = f"1. [follow-up] Important restoration instruction  {marker_text}"
    _, probe_body = followup_issue(REPO, pr, 4, url, comment_id, (probe_finding,), "low")
    pad = target_len - len(probe_body)
    assert pad >= 0
    finding = f"1. [follow-up] Important restoration instruction {'x' * pad} {marker_text}"
    title, body = followup_issue(REPO, pr, 4, url, comment_id, (finding,), "low")
    assert len(body) == target_len
    return title, body


def test_f15_body_size_exclusion_preserves_weekly_cadence_without_perpetual_retry(
    tmp_path: Path,
) -> None:
    full_dir = tmp_path / "full-size-weekly"
    full_dir.mkdir()
    db_path = full_dir / "orch.db"
    now = [NOW]
    title, body = _sized_followup_issue(pr=42, comment_id="1001", target_len=ISSUE_BODY_LIMIT)
    client = _FakeFollowupClient(
        issues={
            (REPO, 300): _snapshot(
                number=300, title=title, body=body, created_at=STALE_AT, comment_count=0
            )
        }
    )
    dispatcher = _make_dispatcher(
        db_path,
        clock=lambda: now[0],
        review_actions=client,
        projects=(Project(repo=REPO),),
        followup_reader=client,
        followup_writer=client,
    )
    _insert_filing(db_path, ticket_id="42", comment_id="1001", title=title, body=body, issue_number=300)

    source = _EmptyPollSource()
    read_counts: list[int] = []
    for offset in (0, 60, 900, 2700, 6300, 13500, 27900, 49500):
        now[0] = NOW + offset
        dispatcher.poll_once(source)
        read_counts.append(len(client.open_ticket_reads))

    assert read_counts == [1, 1, 1, 1, 1, 1, 1, 1]
    snap = client.issues[(REPO, 300)]
    assert isinstance(snap, FollowupIssueSnapshot)
    assert snap.state == "open"
    assert snap.body == body
    assert client.posted_comments == []
    assert client.closed_issues == []
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]
    assert dispatcher.followups.sweep_schedule() == FollowupSweepSchedule(
        last_completed_at=NOW, retry_at=None, failures=0
    )

    now[0] = NOW + FOLLOWUP_SWEEP_SECONDS
    dispatcher.poll_once(source)
    assert len(client.open_ticket_reads) == 2
    snap_after = client.issues[(REPO, 300)]
    assert isinstance(snap_after, FollowupIssueSnapshot)
    assert snap_after.state == "open"
    assert snap_after.body == body
    assert client.posted_comments == []
    assert client.closed_issues == []
    assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]
    assert dispatcher.followups.sweep_schedule() == FollowupSweepSchedule(
        last_completed_at=NOW + FOLLOWUP_SWEEP_SECONDS, retry_at=None, failures=0
    )

    transient_dir = tmp_path / "transient-inventory-failure"
    transient_dir.mkdir()
    t_db = transient_dir / "orch.db"
    t_now = [NOW]
    t_client = _FakeFollowupClient(open_tickets={REPO: RuntimeError("transient outage")})
    t_dispatcher = _make_dispatcher(
        t_db,
        clock=lambda: t_now[0],
        review_actions=t_client,
        projects=(Project(repo=REPO),),
        followup_reader=t_client,
        followup_writer=t_client,
    )
    t_title, t_body = _insert_filing(t_db, ticket_id="43", comment_id="1002", issue_number=301)
    t_client.issues[(REPO, 301)] = _snapshot(
        number=301, title=t_title, body=t_body, created_at=STALE_AT, comment_count=0
    )

    t_dispatcher.poll_once(_EmptyPollSource())
    t_schedule = t_dispatcher.followups.sweep_schedule()
    assert t_schedule.last_completed_at is None
    assert t_schedule.failures == 1
    assert t_schedule.retry_at == NOW + FOLLOWUP_SWEEP_RETRY_BASE_SECONDS


def test_f16_near_limit_fresh_notice_never_posts_misleading_notice_and_preserves_candidate(
    tmp_path: Path,
) -> None:
    def run_scripted_case(
        case_dir: Path,
        *,
        issue_number: int,
        title: str,
        body: str,
        posted_comment_id: int,
        initial_comments: Sequence[dict[str, object]] = (),
        on_issue_get: object | None = None,
    ) -> tuple[Followups, Path, GitHubReviewActions, dict[str, object]]:
        case_dir.mkdir()
        state: dict[str, object] = {
            "state": "open",
            "body": body,
            "labels": [],
            "closed_by": None,
            "comments": list(initial_comments),
            "patches": 0,
            "issue_gets": 0,
        }

        def runner(argv: Sequence[str], timeout: float) -> GhResult:
            assert timeout > 0
            args = tuple(argv[len(GH) + 1 :])
            if args == ("user",):
                return GhResult(0, json.dumps({"login": "shared-ops"}), "")
            if args == ("--paginate", f"repos/{REPO}/issues?state=open&per_page=100"):
                open_list = (
                    []
                    if state["state"] != "open"
                    else [{"number": issue_number, "body": state["body"]}]
                )
                return GhResult(0, json.dumps(open_list), "")
            if args == (f"repos/{REPO}/issues/{issue_number}",):
                state["issue_gets"] = int(state["issue_gets"]) + 1
                if callable(on_issue_get):
                    on_issue_get(int(state["issue_gets"]), state)
                payload = _issue_json(
                    number=issue_number,
                    state=str(state["state"]),
                    title=title,
                    body=str(state["body"]),
                    labels=tuple(state["labels"]),
                    created_at=STALE_AT,
                    author="shared-ops",
                    author_type="User",
                    comments=len(state["comments"]),
                )
                payload["closed_by"] = state["closed_by"]
                return GhResult(0, json.dumps(payload), "")
            if args == ("--paginate", f"repos/{REPO}/issues/{issue_number}/comments?per_page=100"):
                return GhResult(0, json.dumps(state["comments"]), "")
            if args[:3] == ("-X", "POST", f"repos/{REPO}/issues/{issue_number}/comments"):
                posted_body = args[4].removeprefix("body=")
                state["comments"].append(
                    {
                        "id": posted_comment_id,
                        "user": {"login": "shared-ops", "type": "User"},
                        "body": posted_body,
                        "created_at": _iso(NOW),
                    }
                )
                return GhResult(0, json.dumps({"id": posted_comment_id}), "")
            if args[:3] == ("-X", "PATCH", f"repos/{REPO}/issues/{issue_number}"):
                state["patches"] = int(state["patches"]) + 1
                _apply_patch_fields(args[3:], state)
                state["closed_by"] = {"login": "shared-ops", "type": "User"}
                return GhResult(0, json.dumps({"state": state["state"]}), "")
            raise AssertionError(f"unexpected gh call: {args}")

        actions = GitHubReviewActions(runner=runner)
        followups, db_path, _ = _make_sweep_followups(case_dir, now=NOW, actions=actions)
        return followups, db_path, actions, state

    near_title, near_body = _sized_followup_issue(pr=42, comment_id="1001", target_len=65466)
    assert len(near_body) == 65466
    followups, db_path, actions, state = run_scripted_case(
        tmp_path / "near-limit-65466",
        issue_number=300,
        title=near_title,
        body=near_body,
        posted_comment_id=8234567890,
    )
    _insert_filing(
        db_path, ticket_id="42", comment_id="1001", title=near_title, body=near_body, issue_number=300
    )

    for pass_idx in range(8):
        sweep_now = NOW + pass_idx * FOLLOWUP_SWEEP_SECONDS
        result = followups.sweep_if_due(
            actions, actions, now=sweep_now, factory_logins=("shared-ops",)
        )
        assert result.ran is True
        assert result.complete is True
        assert result.closed == ()
        assert result.deferred == ()
        assert [(d.group.issue_number, d.reason) for d in result.preserved] == [
            (300, "body-too-large")
        ]
        assert len(state["comments"]) == 0
        assert state["patches"] == 0
        assert state["state"] == "open"
        assert state["body"] == near_body
        assert followups.sweep_schedule() == FollowupSweepSchedule(
            last_completed_at=sweep_now, retry_at=None, failures=0
        )
        assert _filing_statuses(db_path) == [("42", "1001", 300, "commented")]

    max_u64 = str(2**64 - 1)
    exact_marker = auto_close_body_marker(REPO, 301, max_u64)
    exact_len = ISSUE_BODY_LIMIT - len(exact_marker) - 2
    exact_title, exact_body = _sized_followup_issue(pr=43, comment_id="1002", target_len=exact_len)
    e_followups, e_db, e_actions, e_state = run_scripted_case(
        tmp_path / "exact-u64-boundary",
        issue_number=301,
        title=exact_title,
        body=exact_body,
        posted_comment_id=2**64 - 1,
    )
    _insert_filing(
        e_db, ticket_id="43", comment_id="1002", title=exact_title, body=exact_body, issue_number=301
    )

    e_result = e_followups.sweep_if_due(e_actions, e_actions, now=NOW, factory_logins=("shared-ops",))
    assert e_result.ran is True
    assert e_result.complete is True
    assert e_result.closed == (FollowupCloseOutcome(REPO, 301, "closed", 1),)
    assert len(e_state["comments"]) == 1
    assert e_state["patches"] == 1
    assert e_state["state"] == "closed"
    assert len(str(e_state["body"])) == ISSUE_BODY_LIMIT
    assert str(e_state["body"]) == f"{exact_body}\n\n{exact_marker}"
    assert "Important restoration instruction" in str(e_state["body"])
    assert "KEEP THIS" in str(e_state["body"])
    assert _filing_statuses(e_db) == [("43", "1002", 301, "auto_closed")]

    over_marker = auto_close_body_marker(REPO, 302, max_u64)
    over_len = ISSUE_BODY_LIMIT - len(over_marker) - 1
    over_title, over_body = _sized_followup_issue(pr=44, comment_id="1003", target_len=over_len)
    o_followups, o_db, o_actions, o_state = run_scripted_case(
        tmp_path / "one-over-u64-boundary",
        issue_number=302,
        title=over_title,
        body=over_body,
        posted_comment_id=2**64 - 1,
    )
    _insert_filing(
        o_db, ticket_id="44", comment_id="1003", title=over_title, body=over_body, issue_number=302
    )

    o_result = o_followups.sweep_if_due(o_actions, o_actions, now=NOW, factory_logins=("shared-ops",))
    assert o_result.ran is True
    assert o_result.complete is True
    assert o_result.closed == ()
    assert o_result.deferred == ()
    assert [(d.group.issue_number, d.reason) for d in o_result.preserved] == [
        (302, "body-too-large")
    ]
    assert len(o_state["comments"]) == 0
    assert o_state["patches"] == 0
    assert o_state["state"] == "open"
    assert o_state["body"] == over_body
    assert _filing_statuses(o_db) == [("44", "1003", 302, "commented")]

    short_marker = auto_close_body_marker(REPO, 303, "47")
    short_len = ISSUE_BODY_LIMIT - len(short_marker) - 2
    short_title, short_body = _sized_followup_issue(pr=45, comment_id="1004", target_len=short_len)
    s_followups, s_db, s_actions, s_state = run_scripted_case(
        tmp_path / "existing-short-notice",
        issue_number=303,
        title=short_title,
        body=short_body,
        posted_comment_id=8234567890,
        initial_comments=(
            {
                "id": 47,
                "user": {"login": "shared-ops", "type": "User"},
                "body": auto_close_comment(REPO, 303),
                "created_at": _iso(NOW - 30),
            },
        ),
    )
    _insert_filing(
        s_db, ticket_id="45", comment_id="1004", title=short_title, body=short_body, issue_number=303
    )

    s_result = s_followups.sweep_if_due(s_actions, s_actions, now=NOW, factory_logins=("shared-ops",))
    assert s_result.ran is True
    assert s_result.complete is True
    assert s_result.closed == (FollowupCloseOutcome(REPO, 303, "closed", 1),)
    assert len(s_state["comments"]) == 1
    assert s_state["patches"] == 1
    assert s_state["state"] == "closed"
    assert len(str(s_state["body"])) == ISSUE_BODY_LIMIT
    assert str(s_state["body"]) == f"{short_body}\n\n{short_marker}"
    assert _filing_statuses(s_db) == [("45", "1004", 303, "auto_closed")]

    mid_title, mid_initial_body, _ = _followup_payload(pr=46, round_number=4, comment_id="1005")
    _, mid_grown_body = _sized_followup_issue(pr=46, comment_id="1005", target_len=65466)

    def grow_before_pre_notice(read_count: int, st: dict[str, object]) -> None:
        if read_count == 2:
            st["body"] = mid_grown_body

    m_followups, m_db, m_actions, m_state = run_scripted_case(
        tmp_path / "mid-sweep-growth",
        issue_number=304,
        title=mid_title,
        body=mid_initial_body,
        posted_comment_id=8234567890,
        on_issue_get=grow_before_pre_notice,
    )
    _insert_filing(
        m_db,
        ticket_id="46",
        comment_id="1005",
        title=mid_title,
        body=mid_initial_body,
        issue_number=304,
    )

    m_result = m_followups.sweep_if_due(m_actions, m_actions, now=NOW, factory_logins=("shared-ops",))
    assert m_result.ran is True
    assert m_result.complete is True
    assert m_result.closed == ()
    assert m_result.deferred == ()
    assert [(d.group.issue_number, d.reason) for d in m_result.preserved] == [
        (304, "body-too-large")
    ]
    assert len(m_state["comments"]) == 0
    assert m_state["patches"] == 0
    assert m_state["state"] == "open"
    assert m_state["body"] == mid_grown_body
    assert _filing_statuses(m_db) == [("46", "1005", 304, "commented")]


@pytest.mark.parametrize(
    ("assignees", "takers", "reason"),
    [
        (("bob",), frozenset({"alice"}), "assigned-elsewhere"),
        (("alice", "bob"), frozenset({"alice"}), "assigned-elsewhere"),
        (("Alice",), frozenset({"alice"}), None),
        ((), frozenset({"alice"}), None),
        (("bob",), None, None),
    ],
)
def test_a_follow_up_given_to_someone_elses_factory_is_left_open(assignees, takers, reason) -> None:
    title, body, _ = _followup_payload(pr=42, round_number=4, comment_id="1001")
    group = FollowupFilingGroup(
        repo=REPO, issue_number=300, ticket_ids=("42",), comment_ids=("1001",), titles=(title,)
    )
    issue = replace(_snapshot(number=300, title=title, body=body, created_at=STALE_AT), assignees=assignees)
    decision = evaluate_followup_issue_guards(group, issue, referenced_by_open=(), now=NOW, takers=takers)
    assert (None if decision is None else decision.reason) == reason
