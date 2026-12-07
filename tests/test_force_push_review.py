"""#207: a force-pushed ticket branch gets a range-diff review, never an old approval,
and CI is read on the new head."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.brief import render_brief
from lib.brief.skills import pinned_paths
from lib.factory_md import parse_factory_context
from lib.queue import Job, _job as queue_job
from lib.update_check import RebaseScope, UpdateClass, rebase_scope
from tests.merge_queue_support import Board, sha
from tests.regenerate_brief_snapshots import BOX_FACTORY_ROOT, FACTORY_MD
from tests.test_dispatcher import ANSWERS, VERDICT
from tests.test_hold_merge_queue import held_board
from tests.test_rebase_scope import Repo

OLD_BASE, NEW_BASE = sha(90), sha(91)
REWRITE = UpdateClass(False, "not a merge of the approved head and base")
CONTEXT = parse_factory_context(FACTORY_MD)[0]
USER_IMPACT_CONTEXT = parse_factory_context(
    FACTORY_MD.replace("review:\n", "review:\n  block_on: user-impact\n")
)[0]
REVIEWER_QUESTIONS = (
    "<!-- orch:v1 kind=questions from=codex-bot role=reviewer -->\n"
    "Should the rewritten edge case keep returning 400?"
)


def brief(job: Job) -> str:
    return render_brief(job, bot="codex-bot", context=CONTEXT, factory_root=BOX_FACTORY_ROOT)


def board_with_rebases(tmp_path: Path, *, start_before_ci: bool = False) -> tuple[Board, list]:
    board = Board(tmp_path)
    board.verdict = REWRITE
    board.factory = replace(board.factory, start_before_ci=start_before_ci)
    calls: list[tuple[str, str, str, str]] = []

    def rebased(repo: str, base: str, last: str, head: str) -> RebaseScope:
        calls.append((repo, base, last, head))
        return RebaseScope(last, OLD_BASE, NEW_BASE)

    board.dispatcher.rebase_classifier = rebased
    return board, calls


def review_details(board: Board) -> list[dict]:
    return [json.loads(row["detail"]) for row in board.jobs("review")]


def test_a_force_push_after_approve_is_not_covered_and_round_2_gets_a_range_diff(
    tmp_path: Path,
) -> None:
    board, calls = board_with_rebases(tmp_path)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)

    pr.push(sha(2))
    board.poll()
    assert board.actions.merges == []
    assert any(
        f"approval at {sha(1)[:12]} does not cover {sha(2)[:12]}" in line for line in board.log
    )

    ready = board.ready(pr, sha(2))
    board.poll()

    assert board.outcome(ready) == "queued-review"
    assert board.state("42")["approved_head"] is None
    assert calls == [("owner/repo", "main", sha(1), sha(2))]
    round_2 = review_details(board)[-1]
    assert (round_2["head"], round_2["round"]) == (sha(2), "2/3")
    assert round_2["rebase"] == {
        "last_reviewed_head": sha(1), "reviewed_base": OLD_BASE, "base": NEW_BASE,
    }
    assert board.actions.merges == []

    job = board.claim("codex")
    text = brief(job)
    assert (
        f"Review the delta with `git range-diff {OLD_BASE}..{sha(1)} {NEW_BASE}..{sha(2)}`"
        in text
    )
    evidence = json.loads(job.request.detail)["evidence"]["findings"]
    assert (evidence["reviewed_head"], evidence["reviewed_base"]) == (sha(1), OLD_BASE)

    board.queue.finish(job.id, owner="codex", handoff_comment_id=f"handoff-{job.id}")
    board.approve(pr, "2/3")
    board.poll()
    board.poll()
    assert board.actions.merges == [(True, sha(2))]


def test_a_force_push_after_revise_gets_a_range_diff_review(tmp_path: Path) -> None:
    board, _calls = board_with_rebases(tmp_path)
    pr = board.open("42", sha(1))
    board.go(pr, "go-42")
    board.poll()
    board.finish("claude")
    board.ready(pr, sha(1))
    board.poll()
    board.finish("codex")
    board.revise(pr, "1/3")
    board.poll()
    board.finish("claude")

    pr.push(sha(2))
    board.ready(pr, sha(2))
    board.poll()

    round_2 = review_details(board)[-1]
    assert (round_2["head"], round_2["round"]) == (sha(2), "2/3")
    assert round_2["rebase"]["last_reviewed_head"] == sha(1)


@pytest.mark.job_bound
@pytest.mark.parametrize("third", ["rewrite", "follow-up"])
def test_a_queued_unreviewed_head_is_never_the_range_diff_baseline(
    tmp_path: Path, third: str
) -> None:
    git = Repo(tmp_path / "git")
    reviewed = git.pr_commit("old = 1\n")
    unreviewed = git.pr_commit("old = 2\n")
    if third == "rewrite":
        latest = git.pr_commit("old = 3\n")
    else:
        (git.root / "more.py").write_text("more = 1\n")
        latest = git.commit("follow-up")
    board, _calls = board_with_rebases(tmp_path)
    board.dispatcher.rebase_classifier = lambda _repo, _base, last, head: rebase_scope(
        git.gitdir, last, head, "refs/heads/main"
    )
    snapshot = board.snapshot
    board.snapshot = lambda pr, fresh=False: replace(
        snapshot(pr, fresh=fresh), ready_starts_review=True
    )
    pr = board.open("42", reviewed)
    pr.mergeable = None
    pr.mergeable_state = None
    first = board.ready(pr, reviewed)
    board.poll()
    assert board.outcome(first) == "queued-review"
    review = board.claim("codex")
    board.queue.finish(review.id, owner="codex", handoff_comment_id=board.approve(pr))
    board.poll()
    assert board.state("42")["approved_head"] == reviewed

    for head in (unreviewed, latest):
        pr.push(head)
        ready = board.ready(pr, head)
        board.poll()
        assert board.outcome(ready) == "queued-review"

    rows = board.jobs("review")
    assert [(row["head"], row["state"]) for row in rows] == [
        (reviewed, "done"), (unreviewed, "queued"), (latest, "queued"),
    ]
    detail = json.loads(rows[-1]["detail"])
    assert detail["evidence"]["findings"]["reviewed_head"] == reviewed
    assert detail["rebase"]["last_reviewed_head"] == reviewed
    assert (
        f"git range-diff {git.base}..{reviewed} {git.base}..{latest}"
        in brief(queue_job(rows[-1], board.queue.connect()))
    )


@pytest.mark.job_bound
def test_a_same_round_approval_is_the_range_diff_baseline(tmp_path: Path) -> None:
    git = Repo(tmp_path / "git")
    revised = git.pr_commit("value = 1\n")
    approved = git.pr_commit("value = 2\n")
    git.git("checkout", "-q", "-B", "pr", git.base)
    (git.root / "feature.py").write_text("value = 1\n")
    reverted = git.commit("pr reworded")
    board = held_board(tmp_path)
    board.dispatcher.rebase_classifier = lambda _repo, _base, last, head: rebase_scope(
        git.gitdir, last, head, "refs/heads/main"
    )
    snapshot = board.snapshot
    board.snapshot = lambda pr, fresh=False: replace(
        snapshot(pr, fresh=fresh), ready_starts_review=True
    )

    def build(head: str) -> str:
        job = board.claim("claude")
        ready = board.ready(pr, head)
        board.queue.finish(job.id, owner="claude", handoff_comment_id=ready)
        board.poll()
        return ready

    def review(verdict) -> None:
        job = board.claim("codex")
        board.queue.finish(job.id, owner="codex", handoff_comment_id=verdict())
        board.poll()

    pr = board.open("42", revised)
    pr.changed_files = ("src/view/Button.tsx",)
    pr.mergeable = None
    pr.mergeable_state = None
    board.go(pr, "go-42")
    board.poll()
    assert board.outcome(build(revised)) == "queued-review"
    review(lambda: board.revise(pr, "1/3"))

    pr.push(approved)
    assert board.outcome(build(approved)) == "queued-review"
    review(lambda: board.approve(pr, "2/3"))
    assert board.state("42")["workflow_state"] == "awaiting-ok"

    pr.push(reverted)
    board.poll()
    row = board.jobs("review")[-1]
    detail = json.loads(row["detail"])
    assert (row["head"], row["state"], detail["round"]) == (reverted, "queued", "2/3")
    assert detail["rebase"]["last_reviewed_head"] == approved
    evidence = detail["evidence"]["findings"]
    assert (evidence["reviewed_head"], evidence["reviewed_base"]) == (approved, git.base)
    assert (
        f"git range-diff {git.base}..{approved} {git.base}..{reverted}"
        in brief(queue_job(row, board.queue.connect()))
    )


def test_a_plain_push_and_a_failed_check_keep_the_generic_delta_line(tmp_path: Path) -> None:
    for name, classifier in (
        ("descendant", lambda *_args: None),
        ("broken", lambda *_args: (_ for _ in ()).throw(OSError("no clone"))),
        ("absent", None),
    ):
        board = Board(tmp_path / name)
        board.verdict = REWRITE
        board.dispatcher.rebase_classifier = classifier
        pr = board.open("42", sha(1))
        board.build_and_approve(pr, mergeable=None)
        pr.push(sha(2))
        board.ready(pr, sha(2))
        board.poll()

        round_2 = review_details(board)[-1]
        assert (round_2["head"], round_2["round"]) == (sha(2), "2/3"), name
        assert "rebase" not in round_2, name
        text = brief(board.claim("codex"))
        assert "(`git range-diff` when the branch was rebased)" in text, name
        with board.queue.connect() as connection:
            errors = [row[0] for row in connection.execute("SELECT error FROM poll_errors")]
        assert ("rebase-check:OSError" in errors) == (name == "broken"), name


def test_ci_is_read_on_the_force_pushed_head_not_the_approved_one(tmp_path: Path) -> None:
    board, _calls = board_with_rebases(tmp_path, start_before_ci=True)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    assert pr.ci[sha(1)] == "success"

    pr.push(sha(2), ci="failure")
    red = board.ready(pr, sha(2))
    board.poll()
    assert board.outcome(red) == "queued-ci-fix"
    assert [row["head"] for row in board.jobs("review")] == [sha(1)]
    assert [row["head"] for row in board.jobs("fix")] == [sha(2)]
    with board.queue.connect() as connection:
        ci_heads = {
            row["head"]: row["status"]
            for row in connection.execute("SELECT head, status FROM ci_events")
        }
    assert ci_heads[sha(2)] == "failure"
    board.finish("claude")

    pr.push(sha(3), ci="pending")
    board.ready(pr, sha(3))
    board.poll()
    round_2 = review_details(board)[-1]
    assert (round_2["head"], round_2["round"]) == (sha(3), "2/3")
    board.finish("codex")
    approve = board.approve(pr, "2/3")
    board.poll()
    assert board.outcome(approve) is None
    assert board.actions.merges == []
    assert board.state("42")["approved_head"] is None

    pr.ci[sha(3)] = "success"
    board.poll()
    board.poll()
    assert board.actions.merges == [(True, sha(3))]


def _force_pushed_round_2_board(tmp_path: Path) -> tuple[Board, object, Repo, str, str, Job]:
    git = Repo(tmp_path / "git")
    first = git.pr_commit("value = 1\n")
    rewritten = git.pr_commit("value = 2\n")
    board, _calls = board_with_rebases(tmp_path)
    board.dispatcher.rebase_classifier = lambda _repo, _base, last, head: rebase_scope(
        git.gitdir, last, head, "refs/heads/main"
    )
    pr = board.open("42", first)
    board.go(pr, "go-42")
    board.poll()
    build_job = board.claim("claude")
    ready_1 = board.ready(pr, first)
    board.queue.finish(build_job.id, owner="claude", handoff_comment_id=ready_1)
    board.poll()
    review_1 = board.claim("codex")
    revise_body = (
        VERDICT.format(round="1/3", head=first, verdict="REVISE", risk="high")
        + "1. [blocking] f-1. Rule: value must be 2. feature.py:1. Saw 1.\n"
    )
    board.post(pr, "revise-1", revise_body, "codex-login")
    board.queue.finish(review_1.id, owner="codex", handoff_comment_id="revise-1")
    board.poll()
    fix_job = board.claim("claude")
    pr.push(rewritten)
    ready_2 = board.ready(pr, rewritten)
    board.queue.finish(fix_job.id, owner="claude", handoff_comment_id=ready_2)
    board.poll()
    review_2 = board.claim("codex")
    return board, pr, git, first, rewritten, review_2


def _assert_force_push_fix_check_brief(job: Job, base: str, first: str, rewritten: str) -> None:
    for context in (CONTEXT, USER_IMPACT_CONTEXT):
        text = render_brief(job, bot="codex-bot", context=context, factory_root=BOX_FACTORY_ROOT)
        assert "Mode: `fix-check`." in text
        assert f"git range-diff {base}..{first} {base}..{rewritten}" in text
        named = pinned_paths(text) or ()
        assert not any(path.endswith("/skills/interrogate/SKILL.md") for path in named)
        assert not any(path.endswith("/skills/blast-radius/SKILL.md") for path in named)


@pytest.mark.job_bound
def test_resumed_review_after_questions_retains_full_scope_and_skills(tmp_path: Path) -> None:
    board, pr, git, first, rewritten, review_2 = _force_pushed_round_2_board(tmp_path)
    _assert_force_push_fix_check_brief(review_2, git.base, first, rewritten)

    board.post(pr, "q-review-2", REVIEWER_QUESTIONS, "codex-login")
    board.queue.finish(review_2.id, owner="codex", handoff_comment_id="q-review-2")
    board.poll()
    assert board.outcome("q-review-2") == "waiting-max"

    board.post(pr, "a-review-2", ANSWERS, "grok-login")
    board.poll()
    assert board.outcome("a-review-2") == "resumed-review"

    resumed = board.claim("codex")
    detail = json.loads(resumed.request.detail)
    assert (detail["head"], detail["round"]) == (rewritten, "2/3")
    assert detail["rebase"] == {
        "last_reviewed_head": first,
        "reviewed_base": git.base,
        "base": git.base,
    }
    _assert_force_push_fix_check_brief(resumed, git.base, first, rewritten)


@pytest.mark.job_bound
def test_resumed_review_after_blocked_retains_full_scope_and_skills(tmp_path: Path) -> None:
    board, pr, git, first, rewritten, review_2 = _force_pushed_round_2_board(tmp_path)
    board.post(
        pr,
        "blocked-2",
        VERDICT.format(round="2/3", head=rewritten, verdict="BLOCKED", risk="high")
        + "Cannot reach staging dependency.\n",
        "codex-login",
    )
    board.queue.finish(review_2.id, owner="codex", handoff_comment_id="blocked-2")
    board.poll()
    assert board.outcome("blocked-2") == "blocked-review"

    board.go(pr, "go-unblock", author="grok-login")
    board.dispatcher.process(board.snapshot(pr))
    assert board.outcome("go-unblock") == "queued-blocked-review"

    resumed = board.claim("codex")
    detail = json.loads(resumed.request.detail)
    assert (detail["head"], detail["round"]) == (rewritten, "2/3")
    assert detail["rebase"] == {
        "last_reviewed_head": first,
        "reviewed_base": git.base,
        "base": git.base,
    }
    _assert_force_push_fix_check_brief(resumed, git.base, first, rewritten)


@pytest.mark.job_bound
def test_overruled_review_at_force_pushed_head_retains_full_scope_and_skills(tmp_path: Path) -> None:
    board, pr, git, first, rewritten, review_2 = _force_pushed_round_2_board(tmp_path)
    repeat_body = (
        f"<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round=2/3 head={rewritten} "
        "ac=unmet verdict=REVISE risk=high repeat=f-1 -->\n"
        "1. [blocking] f-1. Rule: value must be 2. feature.py:1. Still 1.\n"
    )
    board.post(pr, "repeat-2", repeat_body, "codex-login")
    board.queue.finish(review_2.id, owner="codex", handoff_comment_id="repeat-2")
    board.poll()
    assert board.outcome("repeat-2") == "waiting-max-repeat"

    board.post(
        pr,
        "go-overrule",
        "<!-- orch:v1 kind=go from=grok-bot role=orchestrator state=building -->\n"
        "Overrule the finding: f-1. Accepted.\n",
        "grok-login",
    )
    board.poll()
    assert board.outcome("go-overrule") == "overruled-finding"

    resumed = board.claim("codex")
    detail = json.loads(resumed.request.detail)
    assert (detail["head"], detail["round"]) == (rewritten, "2/3")
    assert detail.get("source") is None
    assert detail["rebase"] == {
        "last_reviewed_head": first,
        "reviewed_base": git.base,
        "base": git.base,
    }
    _assert_force_push_fix_check_brief(resumed, git.base, first, rewritten)


@pytest.mark.job_bound
def test_resumed_rebase_only_review_after_questions_retains_source_and_scope(tmp_path: Path) -> None:
    git = Repo(tmp_path / "git")
    first = git.pr_commit("value = 1\n")
    rebased = git.pr_commit("value = 2\n")
    board, _calls = board_with_rebases(tmp_path)
    board.dispatcher.rebase_classifier = lambda _repo, _base, last, head: rebase_scope(
        git.gitdir, last, head, "refs/heads/main"
    )
    pr = board.open("42", first)
    board.go(pr, "go-42")
    board.poll()
    build_job = board.claim("claude")
    ready_1 = board.ready(pr, first)
    board.queue.finish(build_job.id, owner="claude", handoff_comment_id=ready_1)
    board.poll()
    review_1 = board.claim("codex")
    board.queue.finish(review_1.id, owner="codex", handoff_comment_id=board.revise(pr, "1/3"))
    board.poll()
    board.finish("claude")

    board.post(pr, "rebase-42", "<!-- orch:v1 kind=rebase from=grok-bot role=orchestrator -->\nRebase.\n", "grok-login")
    board.poll()
    assert board.outcome("rebase-42") == "queued-rebase"
    rebase_fix = board.claim("claude")
    pr.push(rebased)
    ready_2 = board.ready(pr, rebased)
    board.queue.finish(rebase_fix.id, owner="claude", handoff_comment_id=ready_2)
    board.poll()

    review_2 = board.claim("codex")
    assert json.loads(review_2.request.detail)["source"] == "rebase"

    board.post(pr, "q-rebase-review", REVIEWER_QUESTIONS, "codex-login")
    board.queue.finish(review_2.id, owner="codex", handoff_comment_id="q-rebase-review")
    board.poll()
    assert board.outcome("q-rebase-review") == "waiting-max"
    board.post(pr, "a-rebase-review", ANSWERS, "grok-login")
    board.poll()
    assert board.outcome("a-rebase-review") == "resumed-review"

    resumed = board.claim("codex")
    detail = json.loads(resumed.request.detail)
    assert detail["source"] == "rebase"
    assert detail["rebase"] == {
        "last_reviewed_head": first,
        "reviewed_base": git.base,
        "base": git.base,
    }
    for context, expected_mode in ((CONTEXT, "full"), (USER_IMPACT_CONTEXT, "fix-check")):
        text = render_brief(resumed, bot="codex-bot", context=context, factory_root=BOX_FACTORY_ROOT)
        assert f"Mode: `{expected_mode}`." in text
        assert f"git range-diff {git.base}..{first} {git.base}..{rebased}" in text
        named = pinned_paths(text) or ()
        assert any(path.endswith("/skills/factory/headless-review/SKILL.md") for path in named) == (expected_mode == "full")
        assert not any(path.endswith("/skills/interrogate/SKILL.md") for path in named)
        assert not any(path.endswith("/skills/blast-radius/SKILL.md") for path in named)
