from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.constants import STOPPED_POLL_SECONDS
from lib.dispatcher import Dispatcher
from lib.handoff_check import expected_for, problems
from lib.hook_t7 import T7Hook
from tests.handoff_store import fitting_verdict
from tests.merge_queue_support import APPROVE, GO, READY, TRUSTED_LOGINS, VERDICT, sha
from tests.test_dispatcher import ANSWERS, PLAN, RETRY
from tests.test_review_before_ci import (
    CI_LOG,
    board_with,
    built_with_ci_pending,
    ci_failure,
    instruction,
    reviewed_at_pending_ci,
)
from tests.test_retry_resume import REASON


def _reviewed_with_handoff(board, pr, head: str, handoff: str) -> None:
    pr.push(head, ci="pending")
    board.ready(pr, head)
    board.poll()
    board.queue.finish(board.claim("codex").id, owner="codex", handoff_comment_id=handoff)


@pytest.mark.parametrize("mode", ["interrupt", "upgrade", "existing-table"])
def test_a_red_ready_back_at_an_older_head_recovers_when_the_verdict_head_was_never_recorded(
    tmp_path: Path, mode: str
) -> None:
    board = board_with(tmp_path, on=True)
    older = sha(1)
    pr = built_with_ci_pending(board, older)
    _reviewed_with_handoff(board, pr, older, "approve-older")
    pr.push(sha(2), ci="failure")
    board.post(pr, "approve-older", APPROVE.format(round="1/3", head=older), "codex-login")
    if mode == "upgrade":
        board.poll()
        with board.queue.connect() as connection:
            connection.execute("DROP TABLE verdict_heads")
    else:
        original = board.dispatcher._mark_handled

        def stop_after_handled(ticket, comment_id, outcome):
            original(ticket, comment_id, outcome)
            if comment_id == "approve-older":
                raise KeyboardInterrupt()

        board.dispatcher._mark_handled = stop_after_handled
        with pytest.raises(KeyboardInterrupt):
            board.poll()
    if mode == "existing-table":
        with board.queue.connect() as connection:
            connection.execute("DELETE FROM verdict_heads WHERE comment_id = 'approve-older'")
            connection.execute("DROP TABLE verdict_heads_floor")
    board.dispatcher = Dispatcher(
        tmp_path / "d.db",
        board.queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=board.actions,
        grok_delivery=board.grok,
        log=board.log.append,
    )
    assert board.outcome("approve-older") == "approve-ci-red-fix"
    board.finish("claude")

    hidden = next(item for item in pr.comments if item.id == "approve-older")
    pr.comments.remove(hidden)
    pr.push(older, ci="failure")
    board.ready(pr, older, "return-ready")
    board.poll()
    pr.comments.append(hidden)
    board.poll()

    fix = board.queue.claim("claude")
    assert fix is not None, "the ready back at the older head left no runnable CI fix"
    assert fix.request.head == older
    assert fix.request.source_comment_id == "return-ready"
    assert CI_LOG in instruction({"detail": fix.request.detail})


def test_a_fresh_database_puts_no_handled_comment_under_the_verdict_head_floor(
    tmp_path: Path,
) -> None:
    board = board_with(tmp_path, on=True)
    _restart(board, tmp_path)
    with board.queue.connect() as connection:
        assert [tuple(row) for row in connection.execute("SELECT * FROM verdict_heads_floor")] == [
            (0,)
        ]


def test_a_stale_verdict_handled_late_does_not_answer_the_newer_review(
    tmp_path: Path,
) -> None:
    board = board_with(tmp_path, on=True)
    older = sha(1)
    pr = built_with_ci_pending(board, older)
    _reviewed_with_handoff(board, pr, older, "approve-older")
    pr.push(sha(2), ci="failure")
    board.post(pr, "approve-older", APPROVE.format(round="1/3", head=older), "codex-login")
    board.poll()
    board.finish("claude")

    newer = sha(3)
    revise = VERDICT.format(round="1/3", head=newer, verdict="REVISE", risk="high")
    board.post(pr, "old-stale-revise", revise, "codex-login")
    hidden = pr.comments.pop()
    pr.push(newer, ci="pending")
    board.ready(pr, newer, "new-review-ready")
    board.poll()
    board.finish("codex")
    pr.push(sha(2), ci="pending")
    pr.comments.append(hidden)
    board.poll()
    assert board.outcome("old-stale-revise").startswith("stale-")

    pr.push(newer, ci="failure")
    board.ready(pr, newer, "red-ready-before-new-verdict")
    board.poll()
    board.post(pr, "new-revise", revise, "codex-login")
    board.poll()

    fixes = [job for job in board.jobs("fix") if job["state"] in ("queued", "running")]
    assert [job["source_comment_id"] for job in fixes] == ["new-revise"]
    assert ci_failure(fixes[0]) == {"failed_checks": ["pytest"]}
    first = board.claim("claude")
    board.queue.finish(first.id, owner="claude", handoff_comment_id="first-fix")
    assert board.queue.claim("claude") is None


def test_a_reviews_own_verdict_handled_stale_still_answers_it(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=True)
    older = sha(1)
    pr = built_with_ci_pending(board, older)
    pr.push(older, ci="pending")
    board.ready(pr, older, "ready-at-older")
    board.poll()
    board.finish("codex")
    pr.push(sha(2), ci="pending")
    revise = VERDICT.format(round="1/3", head=older, verdict="REVISE", risk="high")
    board.post(pr, "revise-older", revise, "codex-login")
    board.poll()
    assert board.outcome("revise-older").startswith("stale-")

    pr.push(older, ci="failure")
    board.ready(pr, older, "red-back-at-older")
    board.poll()

    fix = board.queue.claim("claude")
    assert fix is not None, "the red ready after an answered review left no runnable CI fix"
    assert fix.request.source_comment_id == "red-back-at-older"
    assert CI_LOG in instruction({"detail": fix.request.detail})


def _restart(board, tmp_path: Path) -> None:
    board.dispatcher = Dispatcher(
        tmp_path / "d.db",
        board.queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=board.actions,
        grok_delivery=board.grok,
        log=board.log.append,
    )


@pytest.mark.parametrize("upgrade", [False, True])
def test_an_upgrade_backfills_the_post_time_of_a_verdict_recorded_before_it(
    tmp_path: Path, upgrade: bool
) -> None:
    board = board_with(tmp_path, on=True)
    older = sha(1)
    pr = built_with_ci_pending(board, older)
    reviewed_at_pending_ci(board, pr, older)
    revise = VERDICT.format(round="1/3", head=older, verdict="REVISE", risk="high")
    board.post(pr, "old-stale-revise", revise, "codex-login")
    board.poll()
    assert board.outcome("old-stale-revise") is None
    hidden = pr.comments.pop()
    if upgrade:
        with board.queue.connect() as connection:
            connection.execute("ALTER TABLE verdict_heads DROP COLUMN posted_at")
        _restart(board, tmp_path)
    pr.push(sha(2), ci="failure")
    board.post(pr, "approve-older", APPROVE.format(round="1/3", head=older), "codex-login")
    board.poll()
    assert board.outcome("approve-older") == "approve-ci-red-fix"
    board.finish("claude")
    newer = sha(3)
    pr.push(newer, ci="pending")
    board.ready(pr, newer, "new-review-ready")
    board.poll()
    board.finish("codex")
    pr.push(sha(2), ci="pending")
    pr.comments.append(hidden)
    board.poll()
    assert board.outcome("old-stale-revise").startswith("stale-")
    with board.queue.connect() as connection:
        posted_at = connection.execute(
            "SELECT posted_at FROM verdict_heads WHERE comment_id = 'old-stale-revise'"
        ).fetchone()[0]
    assert posted_at == hidden.created_at

    pr.push(newer, ci="failure")
    board.ready(pr, newer, "red-ready-before-new-verdict")
    board.poll()
    board.post(
        pr,
        "new-revise",
        VERDICT.format(round="1/3", head=newer, verdict="REVISE", risk="high"),
        "codex-login",
    )
    board.poll()

    fixes = [job for job in board.jobs("fix") if job["state"] in ("queued", "running")]
    assert [job["source_comment_id"] for job in fixes] == ["new-revise"]
    assert ci_failure(fixes[0]) == {"failed_checks": ["pytest"]}


def _handled_ready_at_a_newer_head(board, pr) -> str:
    board.ready(pr, sha(2), "wrong-head-ready")
    board.poll()
    assert board.outcome("wrong-head-ready") == "stale-ready-head"
    return "wrong-head-ready"


def _handled_untrusted_go(board, pr) -> str:
    pr.push(sha(2), ci="pending")
    board.go(pr, "untrusted-go", author="stranger")
    board.poll()
    assert board.outcome("untrusted-go") == "rejected-go-author"
    return "untrusted-go"


@pytest.mark.parametrize("omitted", [False, True])
@pytest.mark.parametrize("upgrade", [False, True])
@pytest.mark.parametrize("handled", [_handled_ready_at_a_newer_head, _handled_untrusted_go])
def test_an_upgrade_never_counts_a_handled_non_verdict_as_the_reviews_verdict(
    tmp_path: Path, upgrade: bool, omitted: bool, handled
) -> None:
    board = board_with(tmp_path, on=True)
    older = sha(1)
    pr = built_with_ci_pending(board, older)
    reviewed_at_pending_ci(board, pr, older)
    comment_id = handled(board, pr)
    if omitted:
        pr.comments.remove(next(item for item in pr.comments if item.id == comment_id))
    if upgrade:
        with board.queue.connect() as connection:
            connection.execute("DROP TABLE verdict_heads")
        _restart(board, tmp_path)
    pr.push(older, ci="failure")
    board.ready(pr, older, "red-ready-before-verdict")
    board.poll()
    board.revise(pr, "1/3")
    board.poll()

    fixes = [job for job in board.jobs("fix") if job["state"] in ("queued", "running")]
    assert [job["source_comment_id"] for job in fixes] == ["revise-42-1/3"]
    assert ci_failure(fixes[0]) == {"failed_checks": ["pytest"]}


ORCHESTRATOR_QUESTIONS = (
    "<!-- orch:v1 kind=questions from=grok-bot role=orchestrator -->\nQuestions.\n"
)


@pytest.mark.parametrize(
    ("body", "author", "outcome"),
    [
        (GO.format(state="building"), "stranger", "rejected-go-author"),
        (PLAN.format(round=1, ac="met"), "claude-login", "rejected-plan-without-plan-job"),
        (ORCHESTRATOR_QUESTIONS, "grok-login", "no-questions"),
        (ANSWERS, "grok-login", "rejected-answers-without-question"),
        (RETRY.format(reason="Try again."), "grok-login", "rejected-retry-not-stuck"),
        (READY.format(head=sha(3)), "claude-login", "stale-ready-head"),
    ],
    ids=["untrusted-go", "plan", "questions", "answers", "retry", "wrong-head-ready"],
)
def test_a_hidden_handled_non_verdict_comment_never_answers_the_review(
    tmp_path: Path, body: str, author: str, outcome: str
) -> None:
    board = board_with(tmp_path, on=True)
    older = sha(1)
    pr = built_with_ci_pending(board, older)
    reviewed_at_pending_ci(board, pr, older)
    pr.push(sha(2), ci="pending")
    board.post(pr, "non-verdict", body, author)
    board.poll()
    assert board.outcome("non-verdict") == outcome
    pr.comments.remove(next(item for item in pr.comments if item.id == "non-verdict"))
    with board.queue.connect() as connection:
        connection.execute("DROP TABLE verdict_heads")
    _restart(board, tmp_path)
    pr.push(older, ci="failure")
    board.ready(pr, older, "red-ready-before-verdict")
    board.poll()
    board.revise(pr, "1/3")
    board.poll()

    fixes = [job for job in board.jobs("fix") if job["state"] in ("queued", "running")]
    assert [job["source_comment_id"] for job in fixes] == ["revise-42-1/3"]
    assert ci_failure(fixes[0]) == {"failed_checks": ["pytest"]}


def _upgrade_from(board, missing: str) -> None:
    with board.queue.connect() as connection:
        connection.execute(f"DROP TABLE {missing}")


@pytest.mark.parametrize("missing", ["verdict_heads_floor", "verdict_heads"])
@pytest.mark.parametrize("omitted", ["stale-revise", "stuck-go"])
def test_a_comment_handled_before_a_retry_never_answers_the_retried_review(
    tmp_path: Path, missing: str, omitted: str
) -> None:
    board = board_with(tmp_path, on=True)
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, pr.head, "review-ready")
    board.poll()
    if omitted == "stale-revise":
        stale = VERDICT.format(round="1/3", head=sha(9), verdict="REVISE", risk="high")
        board.post(pr, omitted, stale, "codex-login")
        board.poll()
        assert board.outcome(omitted) == "stale-revise"
    board.fail("codex")
    board.poll()
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    board.fail("codex")
    board.poll()
    assert board.state("42")["stuck_reason"] == "job-failed-2"
    if omitted == "stuck-go":
        board.go(pr, omitted)
        board.now[0] += STOPPED_POLL_SECONDS
        board.poll()
        assert board.outcome(omitted) == "ticket-stuck"
    pr.comments.remove(next(item for item in pr.comments if item.id == omitted))
    _upgrade_from(board, missing)
    _restart(board, tmp_path)
    board.post(pr, "retry-review", REASON, "grok-login")
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    assert board.outcome("retry-review") == "queued-retry-review"
    board.finish("codex")
    pr.push(pr.head, ci="failure")
    board.ready(pr, pr.head, "red-ready")
    board.poll()
    board.revise(pr, "1/3")
    board.poll()

    fixes = [job for job in board.jobs("fix") if job["state"] in ("queued", "running")]
    assert board.outcome("red-ready") == "ci-red-in-flight"
    assert [job["source_comment_id"] for job in fixes] == ["revise-42-1/3"]


@pytest.mark.parametrize("missing", ["verdict_heads_floor", "verdict_heads"])
def test_a_blocked_verdict_still_answers_its_review_and_stops_the_ticket(
    tmp_path: Path, missing: str
) -> None:
    board = board_with(tmp_path, on=True)
    board.dispatcher.hooks = (T7Hook(),)
    pr = built_with_ci_pending(board, sha(1))
    _reviewed_with_handoff(board, pr, pr.head, "blocked-review")
    blocked = VERDICT.format(round="1/3", head=pr.head, verdict="BLOCKED", risk="high")
    board.post(pr, "blocked-review", blocked, "codex-login")
    board.poll()
    assert board.outcome("blocked-review") == "blocked-review"
    pr.comments.remove(next(item for item in pr.comments if item.id == "blocked-review"))
    _upgrade_from(board, missing)
    _restart(board, tmp_path)
    board.dispatcher.hooks = (T7Hook(),)
    pr.push(pr.head, ci="failure")
    board.ready(pr, pr.head, "red-ready")
    board.poll()

    assert board.state("42")["workflow_state"] == "blocked"
    assert [job["state"] for job in board.jobs("review")] == ["done"]
    assert board.queue.claim("claude") is None


@pytest.mark.parametrize("missing", ["verdict_heads_floor", "verdict_heads"])
def test_a_blocked_report_handled_by_a_hook_never_answers_the_review(
    tmp_path: Path, missing: str
) -> None:
    board = board_with(tmp_path, on=True)
    board.dispatcher.hooks = (T7Hook(),)
    pr = built_with_ci_pending(board, sha(1))
    reviewed_at_pending_ci(board, pr, pr.head)
    blocked = "<!-- orch:v1 kind=stuck from=claude-bot role=builder state=blocked -->\nBlocked."
    board.post(pr, "builder-blocked", blocked, "claude-login")
    board.poll()
    assert board.outcome("builder-blocked") == "woke-grok-blocked"
    pr.comments.remove(next(item for item in pr.comments if item.id == "builder-blocked"))
    _upgrade_from(board, missing)
    _restart(board, tmp_path)
    board.dispatcher.hooks = (T7Hook(),)
    pr.push(pr.head, ci="failure")
    board.ready(pr, pr.head, "red-ready")
    board.poll()
    board.revise(pr, "1/3")
    board.poll()

    fixes = [job for job in board.jobs("fix") if job["state"] in ("queued", "running")]
    assert [job["source_comment_id"] for job in fixes] == ["revise-42-1/3"]
    assert ci_failure(fixes[0]) == {"failed_checks": ["pytest"]}


def test_an_interrupted_retry_never_takes_the_earlier_attempts_verdict(tmp_path: Path) -> None:
    board = board_with(tmp_path, on=True)
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, pr.head, "review-ready")
    board.poll()
    stale = VERDICT.format(round="1/3", head=sha(9), verdict="REVISE", risk="high")
    board.post(pr, "stale-revise", stale, "codex-login")
    board.poll()
    assert board.outcome("stale-revise") == "stale-revise"
    board.fail("codex")
    board.poll()
    board.now[0] += STOPPED_POLL_SECONDS
    board.poll()
    board.fail("codex")
    board.poll()
    assert board.state("42")["stuck_reason"] == "job-failed-2"
    pr.comments.remove(next(item for item in pr.comments if item.id == "stale-revise"))
    _upgrade_from(board, "verdict_heads")
    _restart(board, tmp_path)
    board.post(pr, "retry-review", REASON, "grok-login")
    original = board.dispatcher._mark_handled

    def stop_before_retry_is_marked(ticket, comment_id, outcome):
        if comment_id == "retry-review":
            raise KeyboardInterrupt()
        return original(ticket, comment_id, outcome)

    board.dispatcher._mark_handled = stop_before_retry_is_marked
    board.now[0] += STOPPED_POLL_SECONDS
    with pytest.raises(KeyboardInterrupt):
        board.poll()
    assert board.outcome("retry-review") is None
    assert board.jobs("review")[-1]["state"] == "queued"
    pr.comments.remove(next(item for item in pr.comments if item.id == "retry-review"))
    _restart(board, tmp_path)
    board.finish("codex")
    pr.push(pr.head, ci="failure")
    board.ready(pr, pr.head, "red-ready")
    board.poll()
    board.revise(pr, "1/3")
    board.poll()

    fixes = [job for job in board.jobs("fix") if job["state"] in ("queued", "running")]
    assert board.outcome("red-ready") == "ci-red-in-flight"
    assert [job["source_comment_id"] for job in fixes] == ["revise-42-1/3"]


@pytest.mark.job_bound
@pytest.mark.parametrize("missing", ["verdict_heads_floor", "verdict_heads"])
@pytest.mark.parametrize(
    ("asked", "outcome"),
    [("No questions.", "no-questions"), ("Which head should I review?", "waiting-max")],
)
def test_a_reviews_own_questions_handoff_never_answers_the_review(
    tmp_path: Path, missing: str, asked: str, outcome: str
) -> None:
    board = board_with(tmp_path, on=True)
    pr = board.open("42", sha(1))
    pr.push(pr.head, ci="pending")
    board.go(pr, "go")
    board.poll()
    build = board.claim("claude")
    board.ready(pr, pr.head, "111111")
    board.queue.finish(build.id, owner="claude", handoff_comment_id="111111")
    board.poll()
    assert board.outcome("111111") == "queued-review"
    review = board.claim("codex")
    body = f"<!-- orch:v1 kind=questions from=codex-bot role=reviewer -->\n{asked}"
    raw = {
        "issue_url": "https://api.github.com/repos/owner/repo/issues/42",
        "user": {"login": "codex-login"},
        "body": body,
    }
    expected = expected_for(review, "codex-bot")
    assert problems(expected, "123456", lambda _: raw, TRUSTED_LOGINS["github"]) == []
    board.post(pr, "123456", body, "codex-login")
    board.queue.finish(review.id, owner="codex", handoff_comment_id="123456")
    board.poll()
    assert board.outcome("123456") == outcome
    assert board.dispatcher._ci_failure_carried(board.snapshot(pr), pr.head) is True
    pr.comments.remove(next(item for item in pr.comments if item.id == "123456"))
    _upgrade_from(board, missing)
    _restart(board, tmp_path)
    pr.push(pr.head, ci="failure")

    assert board.dispatcher._ci_failure_carried(board.snapshot(pr), pr.head) is True


@pytest.mark.parametrize("missing", ["verdict_heads_floor", "verdict_heads"])
def test_a_reviews_own_unparsed_handoff_never_answers_the_review(
    tmp_path: Path, missing: str
) -> None:
    board = board_with(tmp_path, on=True)
    board.dispatcher.hooks = (T7Hook(),)
    pr = built_with_ci_pending(board, sha(1))
    board.ready(pr, pr.head, "review-ready")
    board.poll()
    unparsed = "<!-- orch:v1 kind=questions from=codex-bot role=reviewer\nNo questions."
    for handoff in ("first-handoff", "retry-handoff"):
        board.post(pr, handoff, unparsed, "codex-login")
        board.queue.finish(board.claim("codex").id, owner="codex", handoff_comment_id=handoff)
        board.poll()
        assert board.outcome(handoff) == "woke-grok-unparsed"
    assert board.dispatcher._ci_failure_carried(board.snapshot(pr), pr.head) is True
    pr.comments.remove(next(item for item in pr.comments if item.id == "retry-handoff"))
    _upgrade_from(board, missing)
    _restart(board, tmp_path)
    board.dispatcher.hooks = (T7Hook(),)
    pr.push(pr.head, ci="failure")

    assert board.dispatcher._ci_failure_carried(board.snapshot(pr), pr.head) is True


@pytest.mark.job_bound
@pytest.mark.parametrize("missing", ["verdict_heads_floor", "verdict_heads"])
def test_a_stale_verdict_still_answers_its_review_after_an_upgrade(
    tmp_path: Path, missing: str
) -> None:
    board = board_with(tmp_path, on=True)
    snapshot = board.snapshot
    board.snapshot = lambda pr, fresh=False: replace(
        snapshot(pr, fresh=fresh), ready_starts_review=True
    )
    pr = board.open("42", sha(1))
    pr.push(pr.head, ci="pending")
    board.ready(pr, pr.head, "111111")
    board.poll()
    assert board.outcome("111111") == "queued-review"
    review = board.claim("codex")
    body = fitting_verdict(VERDICT.format(round="1/3", head=sha(1), verdict="REVISE", risk="high"))
    raw = {
        "issue_url": "https://api.github.com/repos/owner/repo/issues/42",
        "user": {"login": "codex-login"},
        "body": body,
    }
    expected = expected_for(review, "codex-bot")
    assert problems(expected, "123456", lambda _: raw, TRUSTED_LOGINS["github"]) == []
    board.post(pr, "123456", body, "codex-login")
    board.queue.finish(review.id, owner="codex", handoff_comment_id="123456")
    pr.push(sha(2), ci="pending")
    board.poll()
    assert board.outcome("123456") == "stale-revise"
    pr.comments[:] = [item for item in pr.comments if item.id not in ("111111", "123456")]
    _upgrade_from(board, missing)
    _restart(board, tmp_path)
    pr.push(sha(1), ci="failure")
    board.ready(pr, pr.head, "234567")
    board.poll()

    active = [
        (job["action"], job["source_comment_id"])
        for action in ("review", "fix")
        for job in board.jobs(action)
        if job["state"] in ("queued", "running")
    ]
    assert board.outcome("234567") == "queued-ci-fix"
    assert active == [("fix", "234567")]
