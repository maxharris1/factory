"""#1434: a trusted `kind=rebase` queues one rebase-only fix that spends no round."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib import job_detail
from lib.brief import brief_kind, render_brief
from lib.brief.common import detail_of
from lib.dispatch.rebase import conflict_files
from lib.dispatch.types import CIResult
from lib.orch_yml import Approvals
from lib.orchestrate import answers_for
from lib.queue import Job, JobRequest
from tests.merge_queue_support import PR, READY, Board, sha
from tests.test_dispatcher import RETRY, fail_once_through_t6
from tests.test_lifecycle import HEADS, Flow, jobs, outcome

REBASE = "<!-- orch:v1 kind=rebase from=grok-bot role=orchestrator -->\nRebase onto the base.\n"
BUILDER_REBASE = "<!-- orch:v1 kind=rebase from=claude-bot role=builder -->\nRebase.\n"


def in_review(tmp_path: Path) -> Flow:
    flow = Flow(tmp_path)
    assert flow.go() == "queued-build"
    flow.finish("claude", f"ready-{HEADS[1][:6]}")
    assert flow.ready(HEADS[1]) == "queued-review"
    flow.finish("codex", "review-held")
    assert flow.state()["workflow_state"] == "review"
    return flow


def set_state(flow: Flow, state: str, review_round: int) -> None:
    with flow.queue.connect() as connection:
        connection.execute(
            "UPDATE ticket_state SET workflow_state = ?, review_round = ?",
            (state, review_round),
        )


def fixes(flow: Flow) -> list:
    return jobs(flow.queue, "fix")


def counts(flow: Flow) -> tuple:
    row = flow.state()
    return row["cap_extra"], row["review_round"]


def decisions(flow: Flow) -> list[tuple]:
    with flow.queue.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT answer_id, question_id, question, choice, answerer FROM decisions"
            )
        ]


def test_trusted_orchestrator_rebase_queues_one_rebase_fix(tmp_path: Path) -> None:
    flow = in_review(tmp_path)
    before, spent = len(fixes(flow)), counts(flow)

    assert flow.post("rebase-42", REBASE, "grok-login") == "queued-rebase"

    [fix] = fixes(flow)[before:]
    detail = json.loads(fix["detail"])
    assert (fix["head"], fix["source_comment_id"]) == (HEADS[1], "rebase-42")
    assert detail["kind"] == "rebase"
    assert detail["rebase"] == {"from_state": "review", "from_head": HEADS[1], "round": spent[1]}
    assert flow.state()["workflow_state"] == "fixing"
    assert counts(flow) == spent
    assert flow.actions.states[-1] == "fixing"
    assert brief_kind(flow.finish("claude")) == "rebase"


@pytest.mark.parametrize(
    ("state", "review_round"),
    [("review", 1), ("fixing", 2), ("awaiting-ok", 2), ("capped", 3), ("capped", 5)],
)
def test_rebase_is_accepted_from_every_listed_state_at_any_round(
    tmp_path: Path, state: str, review_round: int
) -> None:
    flow = in_review(tmp_path)
    set_state(flow, state, review_round)
    before, spent = len(fixes(flow)), counts(flow)

    assert flow.post("rebase-42", REBASE, "grok-login") == "queued-rebase"

    [fix] = fixes(flow)[before:]
    assert detail_of_row(fix)["rebase"] == {
        "from_state": state,
        "from_head": HEADS[1],
        "round": review_round,
    }
    assert (flow.state()["workflow_state"], counts(flow)) == ("fixing", spent)
    with flow.queue.connect() as connection:
        source = connection.execute(
            "SELECT source FROM ticket_transitions ORDER BY rowid DESC LIMIT 1"
        ).fetchone()["source"]
    assert source == ("set-state" if state == "fixing" else "rebase-queued")


def detail_of_row(row) -> dict:
    return json.loads(row["detail"])


@pytest.mark.parametrize(
    ("author", "body"),
    [("stranger-login", REBASE), ("claude-login", BUILDER_REBASE)],
)
def test_untrusted_rebase_is_refused_with_no_job(tmp_path: Path, author: str, body: str) -> None:
    flow = in_review(tmp_path)
    before = len(jobs(flow.queue))

    assert flow.post("rebase-42", body, author) == "rejected-rebase-author"

    assert [row for row in jobs(flow.queue) if row["recipient"] != "grok"] == [
        row for row in jobs(flow.queue)[:before] if row["recipient"] != "grok"
    ]
    assert flow.state()["workflow_state"] == "review"
    assert decisions(flow) == []


def test_approver_rebase_queues_with_the_app_switch_on(tmp_path: Path) -> None:
    flow = in_review(tmp_path)
    approvals = Approvals(app_trust=True, logins=frozenset({"max-login"}))
    flow.dispatcher.approvals = approvals
    flow.dispatcher.holds.approvals = approvals
    before = len(fixes(flow))

    assert flow.post("rebase-42", REBASE, "max-login") == "queued-rebase"

    [fix] = fixes(flow)[before:]
    assert detail_of_row(fix)["kind"] == "rebase"


def test_replayed_rebase_queues_once(tmp_path: Path) -> None:
    flow = in_review(tmp_path)
    assert flow.post("rebase-42", REBASE, "grok-login") == "queued-rebase"
    after = len(jobs(flow.queue))
    with flow.queue.connect() as connection:
        connection.execute("DELETE FROM handled_comments WHERE comment_id = 'rebase-42'")

    flow.dispatcher.process(flow.snapshot())

    assert outcome(flow.queue, "rebase-42") == "queued-rebase"
    assert len(jobs(flow.queue)) == after
    assert len(decisions(flow)) == 1


def test_rebase_with_a_job_active_is_refused(tmp_path: Path) -> None:
    flow = Flow(tmp_path)
    assert flow.go() == "queued-build"
    flow.finish("claude", f"ready-{HEADS[1][:6]}")
    assert flow.ready(HEADS[1]) == "queued-review"
    before = len(fixes(flow))

    assert flow.post("rebase-42", REBASE, "grok-login") == "rejected-rebase-job-active"

    assert len(fixes(flow)) == before
    assert flow.state()["workflow_state"] == "review"


def test_rebase_in_building_is_refused(tmp_path: Path) -> None:
    flow = in_review(tmp_path)
    set_state(flow, "building", 0)

    assert flow.post("rebase-42", REBASE, "grok-login") == "rejected-rebase-state"

    assert flow.state()["workflow_state"] == "building"


def test_rebase_fix_on_a_ticket_with_a_range_diff_review_does_not_raise(tmp_path: Path) -> None:
    flow = in_review(tmp_path)
    scope = {"last_reviewed_head": HEADS[0], "reviewed_base": HEADS[4], "base": HEADS[5]}
    with flow.queue.connect() as connection:
        review = connection.execute(
            "SELECT id, detail FROM jobs WHERE action = 'review' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?",
            (json.dumps({**json.loads(review["detail"]), "rebase": scope}), review["id"]),
        )

    assert flow.post("rebase-42", REBASE, "grok-login") == "queued-rebase"

    assert detail_of_row(fixes(flow)[-1])["rebase"] == {
        "from_state": "review",
        "from_head": HEADS[1],
        "round": 0,
    }


def test_rebase_on_handed_off_under_cap_is_not_a_reopen(tmp_path: Path) -> None:
    flow = Flow(tmp_path)
    flow.hand_off_at(2)
    before, spent = len(fixes(flow)), counts(flow)

    assert flow.post("rebase-42", REBASE, "grok-login") == "queued-rebase"

    row = flow.state()
    assert (row["workflow_state"], row["reopen_hold"]) == ("fixing", None)
    assert counts(flow) == spent
    assert flow.actions.linear_reopens == []
    [fix] = fixes(flow)[before:]
    assert fix["head"] == HEADS[2]
    claimed = flow.finish("claude")
    assert detail_of(claimed)["kind"] == "rebase"
    assert detail_of(claimed)["rebase"] == {
        "from_state": "handed-off",
        "from_head": HEADS[2],
        "round": spent[1],
        "handoff_approve_comment_id": "approve-2/3",
        "handoff_approved_head": HEADS[2],
        "handoff_review_round": 2,
    }


def test_rebase_records_the_trigger_decision(tmp_path: Path) -> None:
    flow = in_review(tmp_path)

    assert flow.post("rebase-42", REBASE, "grok-login") == "queued-rebase"

    assert decisions(flow) == [
        ("rebase-42", "rebase-42", "rebase:rebase-42", "Rebase onto origin/main queued", "grok-login")
    ]


def test_the_decision_names_the_project_base(tmp_path: Path) -> None:
    flow = in_review(tmp_path)
    flow.factory = replace(flow.factory, base_branch="dev")

    assert flow.post("rebase-42", REBASE, "grok-login") == "queued-rebase"

    assert [row[3] for row in decisions(flow)] == ["Rebase onto origin/dev queued"]


def ready_waiting_on_ci(tmp_path: Path) -> Flow:
    flow = Flow(tmp_path)
    assert flow.go() == "queued-build"
    flow.finish("claude", f"ready-{HEADS[1][:6]}")
    assert flow.ready(HEADS[1]) == "queued-review"
    flow.finish("codex", "revise-1/3")
    assert flow.revise("1/3") == "queued-review-fix"
    flow.finish("claude", f"ready-{HEADS[2][:6]}")
    flow.ci = "pending"
    assert flow.ready(HEADS[2]) is None
    assert flow.queue.outstanding() == ()
    assert flow.post("rebase-42", REBASE, "grok-login") == "queued-rebase"
    return flow


@pytest.mark.parametrize("claim_rebase", [False, True])
def test_a_ready_waiting_on_ci_does_not_overtake_the_rebase(
    tmp_path: Path, claim_rebase: bool
) -> None:
    flow = ready_waiting_on_ci(tmp_path)
    if claim_rebase:
        assert flow.queue.claim("claude") is not None
    flow.ci = "success"

    flow.dispatcher.process(flow.snapshot())

    assert [job.request.action for job in flow.queue.outstanding()] == ["fix"]
    assert detail_of(flow.queue.outstanding()[0])["kind"] == "rebase"
    assert flow.state()["workflow_state"] == "fixing"
    assert outcome(flow.queue, f"ready-{HEADS[2][:6]}") == "ready-superseded-by-rebase"


def test_the_rebase_fix_ready_still_starts_review(tmp_path: Path) -> None:
    flow = ready_waiting_on_ci(tmp_path)
    flow.ci = "success"
    flow.dispatcher.process(flow.snapshot())
    flow.finish("claude", "ready-after-rebase")

    assert flow.post("ready-after-rebase", READY.format(head=HEADS[2]), "claude-login") == (
        "queued-review"
    )

    assert [job.request.action for job in flow.queue.outstanding()] == ["review"]
    assert flow.state()["workflow_state"] == "review"


def approved(tmp_path: Path, ship: str) -> tuple[Board, PR]:
    board = Board(tmp_path, ship=ship)
    pr = board.open("42", sha(1))
    board.build_and_approve(pr, mergeable=None)
    return board, pr


def queue_update(board: Board, pr: PR) -> str:
    return board.queue.enqueue(
        JobRequest(
            repo=pr.repo,
            ticket_id=pr.number,
            action="update-from-main",
            recipient="claude",
            source_comment_id="approve-42",
            timeout_seconds=3600,
            head=pr.head,
        ),
        dedupe_key="t-update:42",
    ).id


@pytest.mark.parametrize(
    ("ship", "state"), [("handoff", "merge-queue"), ("after:max", "waiting-external")]
)
def test_rebase_from_the_merge_queue_clears_the_approval_and_cancels_the_update(
    tmp_path: Path, ship: str, state: str
) -> None:
    board, pr = approved(tmp_path, ship)
    row = board.state("42")
    assert (row["workflow_state"], row["approved_head"]) == (state, pr.head)
    spent = row["review_round"]
    approval = {name: row[name] for name in ("approved_head", "approved_at", "approve_comment_id")}
    queue_update(board, pr)

    board.post(pr, "rebase-42", REBASE, "grok-login")
    board.poll()

    assert board.outcome("rebase-42") == "queued-rebase"
    row = board.state("42")
    assert (row["workflow_state"], row["approved_head"], row["approve_comment_id"]) == (
        "fixing",
        None,
        None,
    )
    assert [job["state"] for job in board.jobs("update-from-main")] == ["cancelled"]
    [fix] = board.jobs("fix")
    assert (fix["state"], fix["head"]) == ("queued", pr.head)
    detail = json.loads(fix["detail"])
    assert detail["kind"] == "rebase"
    assert detail["rebase"] == {
        "from_state": state,
        "from_head": pr.head,
        "round": spent,
        **approval,
    }
    pr.mergeable, pr.mergeable_state = True, "clean"
    board.poll()
    assert board.actions.merges == []


def test_a_running_update_refuses_the_rebase_and_keeps_the_approval(tmp_path: Path) -> None:
    board, pr = approved(tmp_path, "handoff")
    queue_update(board, pr)
    board.claim("claude")

    board.post(pr, "rebase-42", REBASE, "grok-login")
    board.poll()

    assert board.outcome("rebase-42") == "rejected-rebase-job-active"
    row = board.state("42")
    assert (row["workflow_state"], row["approved_head"]) == ("merge-queue", pr.head)
    assert [job["state"] for job in board.jobs("update-from-main")] == ["running"]
    assert board.jobs("fix") == []


@pytest.mark.parametrize(
    "state",
    [
        "planning",
        "plan-check",
        "building",
        "questions",
        "blocked",
        "updating",
        "waiting-max",
        "handed-off-externally",
    ],
)
def test_a_rebase_in_any_other_state_is_refused_with_no_job(tmp_path: Path, state: str) -> None:
    flow = in_review(tmp_path)
    set_state(flow, state, 1)
    before = len(harness_jobs(flow))

    assert flow.post("rebase-42", REBASE, "grok-login") == "rejected-rebase-state"

    assert len(harness_jobs(flow)) == before
    assert flow.state()["workflow_state"] == state
    assert decisions(flow) == []


def test_a_rebase_on_a_pr_with_no_head_is_refused_with_no_job(tmp_path: Path) -> None:
    flow = in_review(tmp_path)
    flow.head = None
    before = len(harness_jobs(flow))

    assert flow.post("rebase-42", REBASE, "grok-login") == "rejected-rebase-no-pr"

    assert len(harness_jobs(flow)) == before
    assert flow.state()["workflow_state"] == "review"
    assert decisions(flow) == []


def harness_jobs(flow: Flow) -> list:
    return [row for row in jobs(flow.queue) if row["recipient"] != "grok"]


CONFLICT = (
    "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n"
    "The rebase onto origin/main stopped on conflicts I cannot resolve without changing behavior:\n"
    "\n"
    "- `lib/dispatch/questions.py`\n"
    "- `tests/test_rebase_kind.py`\n"
    "\n"
    "HEAD is back at the PR head and nothing was pushed. Which side should win?\n"
)
ANSWERS = "<!-- orch:v1 kind=answers from=grok-bot role=orchestrator -->\nKeep main's side.\n"


def conflicted(tmp_path: Path, body: str = CONFLICT) -> tuple[Flow, dict]:
    flow = in_review(tmp_path)
    assert flow.post("rebase-42", REBASE, "grok-login") == "queued-rebase"
    rebase = detail_of(flow.finish("claude", "conflict-1"))["rebase"]
    assert flow.post("conflict-1", body, "claude-login") == "waiting-max"
    return flow, rebase


def test_a_rebase_conflict_parks_on_max_at_the_unchanged_head(tmp_path: Path) -> None:
    flow, _ = conflicted(tmp_path)

    row = flow.state()
    assert (row["workflow_state"], row["paused_action"], row["paused_question_id"]) == (
        "waiting-max",
        "fix",
        "conflict-1",
    )
    assert row["paused_head"] == HEADS[1] == flow.head
    assert flow.actions.states[-1] == "waiting-max"
    [wake] = [job for job in jobs(flow.queue, "clarify") if job["source_comment_id"] == "conflict-1"]
    assert wake["head"] == HEADS[1]


QUESTIONS = "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\n"
CONFLICT_FORMATS = {
    "dash bullets": CONFLICT,
    "star bullets": "Conflicted files:\n* `lib/dispatch/questions.py`\n* `tests/test_rebase_kind.py`\n",
    "dotted numbers": "Conflicted files:\n1. lib/dispatch/questions.py\n2. tests/test_rebase_kind.py\n",
    "paren numbers": (
        "Conflicted files:\n1) `lib/dispatch/questions.py`\n2) `tests/test_rebase_kind.py`\n"
        "Which side should I keep?\n"
    ),
    "prose": (
        "HEAD is back at `0123abc`. The rebase onto `main` stopped in "
        "`lib/dispatch/questions.py` and `tests/test_rebase_kind.py`. Which side should I keep?\n"
    ),
    "fenced name-only output": (
        "`git diff --name-only --diff-filter=U` printed:\n\n```\n"
        "lib/dispatch/questions.py\ntests/test_rebase_kind.py\n```\n\nWhich side should I keep?\n"
    ),
    "bare lines": "Conflicted files:\nlib/dispatch/questions.py\ntests/test_rebase_kind.py\nThanks.\n",
}


@pytest.mark.parametrize("body", CONFLICT_FORMATS.values(), ids=CONFLICT_FORMATS.keys())
def test_a_rebase_conflict_records_the_outcome_with_its_files(tmp_path: Path, body: str) -> None:
    flow, _ = conflicted(tmp_path, body if body.startswith("<!--") else QUESTIONS + body)

    assert decisions(flow)[-1] == (
        "conflict-1",
        "conflict-1",
        "rebase-conflict:conflict-1",
        "Conflict: waiting on Max; files: lib/dispatch/questions.py, tests/test_rebase_kind.py",
        "claude-login",
    )


ROOT_FILE_FORMATS = {
    "prose": "Conflicts in `Makefile` and `Dockerfile`. Which side should I keep?\n",
    "prose past refs and flags": (
        "HEAD is back at `0123abc` after `git rebase --abort`; `--abort` ended the rebase onto "
        "`origin/main` at `HEAD`. Conflicts in `Makefile` and `Dockerfile`.\n"
    ),
    "plain list": "Conflicted files:\n- Makefile\n- Dockerfile\n",
    "bare lines": "Conflicted files:\nMakefile\nDockerfile\nThanks.\n",
    "fenced": "```\nMakefile\nDockerfile\n```\nWhich side should I keep?\n",
}


@pytest.mark.parametrize("body", ROOT_FILE_FORMATS.values(), ids=ROOT_FILE_FORMATS.keys())
def test_a_rebase_conflict_keeps_root_files_without_a_dot(tmp_path: Path, body: str) -> None:
    flow, _ = conflicted(tmp_path, QUESTIONS + body)

    assert decisions(flow)[-1][3] == "Conflict: waiting on Max; files: Makefile, Dockerfile"


def test_conflict_files_keeps_backticked_root_files() -> None:
    body = "Conflicts in `Makefile` and `Dockerfile`. Which side should I keep?"

    assert conflict_files(body) == ("Makefile", "Dockerfile")


def test_a_question_after_an_ordinary_fix_records_no_conflict(tmp_path: Path) -> None:
    flow = Flow(tmp_path)
    assert flow.go() == "queued-build"
    flow.finish("claude", f"ready-{HEADS[1][:6]}")
    assert flow.ready(HEADS[1]) == "queued-review"
    flow.finish("codex", "revise-1/3")
    assert flow.revise("1/3") == "queued-review-fix"
    flow.finish("claude", "conflict-1")

    assert flow.post("conflict-1", CONFLICT, "claude-login") == "waiting-max"

    assert [row for row in decisions(flow) if row[2].startswith("rebase-conflict:")] == []


def test_maxs_answer_resumes_the_rebase_not_a_ci_fix(tmp_path: Path) -> None:
    flow, rebase = conflicted(tmp_path)
    red = CIResult("failure", log="failed: pytest")
    snapshot = flow.snapshot
    flow.snapshot = lambda: replace(snapshot(), ci={HEADS[1]: red})
    before = len(fixes(flow))

    assert flow.post("answers-1", ANSWERS, "grok-login") == "resumed-fix"

    [fix] = fixes(flow)[before:]
    detail = detail_of_row(fix)
    assert (fix["head"], detail["kind"], detail["rebase"]) == (HEADS[1], "rebase", rebase)
    assert "ci_failure" not in detail
    assert flow.state()["workflow_state"] == "fixing"
    resumed = flow.finish("claude")
    assert brief_kind(resumed) == "rebase"
    brief = render_brief(resumed, bot="claude-bot", context=None)
    assert "git rebase --abort" in brief and "resumes a paused step" in brief


def test_resumed_rebase_with_real_answer_url_quotes_ruling_without_decided_section(
    tmp_path: Path,
) -> None:
    flow, _ = conflicted(tmp_path)
    answer_url = "https://github.com/owner/repo/pull/42#issuecomment-121"
    flow.add("121", ANSWERS, "grok-login")
    flow.comments[-1] = replace(flow.comments[-1], url=answer_url)
    flow.dispatcher.process(flow.snapshot())

    resumed = flow.finish("claude")
    assert brief_kind(resumed) == "rebase"
    brief = render_brief(resumed, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert prose.count("Keep main's side.") == 1
    assert answer_url in prose
    assert "Decided" not in prose
    assert '"decisions"' not in job_data
    assert "Keep main's side." not in job_data


def test_resumed_rebase_with_edited_answer_links_without_quoting_or_pointing_to_decided(
    tmp_path: Path,
) -> None:
    flow, _ = conflicted(tmp_path)
    answer_url = "https://github.com/owner/repo/pull/42#issuecomment-121"
    flow.add("121", ANSWERS, "grok-login")
    flow.comments[-1] = replace(flow.comments[-1], url=answer_url)
    flow.dispatcher.process(flow.snapshot())

    resumed = flow.finish("claude")
    detail = detail_of(resumed)
    detail["evidence"]["instructions"]["prose"] = None
    edited_job = replace(resumed, request=replace(resumed.request, detail=json.dumps(detail)))
    brief = render_brief(edited_job, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert f"read it at {answer_url}" in prose
    assert "Keep main's side." not in brief
    assert "Decided" not in prose
    assert '"decisions"' not in job_data


@pytest.mark.parametrize(
    ("action", "extra"),
    [
        ("fix", {"kind": "merge-only"}),
        ("update-from-main", {}),
    ],
    ids=["fix-merge-only", "update-from-main"],
)
def test_resumed_merge_only_with_real_answer_url_quotes_ruling_without_decided_section(
    action: str, extra: dict[str, object]
) -> None:
    answer_url = "https://github.com/owner/repo/pull/42#issuecomment-121"
    detail = {
        **extra,
        "action": action,
        "base_branch": "main",
        "gitBranchName": "factory/issue-42",
        "head": HEADS[1],
        "pr_number": "42",
        "resume": True,
        "decisions": [
            {
                "question": "Which side wins?",
                "options": [],
                "choice": "Keep main's side.",
                "answerer": "grok-login",
                "answered_at": 1700000000,
                "url": answer_url,
                "answer_id": "121",
                "position": 0,
            }
        ],
        "evidence": {
            "instructions": {
                "cause": "answers",
                "prose": "Keep main's side.",
                "url": answer_url,
                "prior_instruction": None,
                "plan_attempt": None,
                "retry_of": None,
                "findings": [],
            }
        },
    }
    job = Job(
        id="job-merge-resume",
        dedupe_key="k",
        request=JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action=action,
            recipient="claude",
            source_comment_id="121",
            timeout_seconds=3600,
            head=HEADS[1],
            detail=json.dumps(detail),
        ),
        state="running",
        created_at=0.0,
        last_activity_at=0.0,
        finished_at=None,
        handoff_comment_id=None,
    )
    assert brief_kind(job) == "merge-only"
    brief = render_brief(job, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert prose.count("Keep main's side.") == 1
    assert answer_url in prose
    assert "Decided" not in prose
    assert '"decisions"' not in job_data
    assert "Keep main's side." not in job_data


def test_resumed_rebase_with_go_answer_conveys_question_and_ruling(tmp_path: Path) -> None:
    question = "Keep upstream timeout and combine both license entries?"
    flow, _ = conflicted(tmp_path, QUESTIONS + question + "\n")
    answer_url = "https://github.com/owner/repo/pull/42#issuecomment-121"
    flow.add("121", ANSWERS.replace("Keep main's side.", "Go."), "grok-login")
    flow.comments[-1] = replace(flow.comments[-1], url=answer_url)
    flow.dispatcher.process(flow.snapshot())

    resumed = flow.finish("claude")
    assert brief_kind(resumed) == "rebase"
    brief = render_brief(resumed, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert question in prose
    assert "Ruling: Go." in prose
    assert answer_url in prose
    assert "Decided" not in prose
    assert '"decisions"' not in job_data
    assert question not in job_data
    assert "Go." not in job_data


def test_resumed_rebase_with_bare_slash_go_conveys_question_and_ruling(tmp_path: Path) -> None:
    question = "Conflicts in `src/parser.py`. Propose: keep main's side in src/parser.py."
    flow, _ = conflicted(tmp_path, QUESTIONS + question + "\n")
    approvals = Approvals(app_trust=True, logins=frozenset({"max-login"}))
    flow.dispatcher.approvals = approvals
    flow.dispatcher.holds.approvals = approvals
    go_url = "https://github.com/owner/repo/pull/42#issuecomment-122"
    flow.add("122", "/go", "max-login")
    flow.comments[-1] = replace(flow.comments[-1], url=go_url)
    flow.dispatcher.process(flow.snapshot())

    resumed = flow.finish("claude")
    assert brief_kind(resumed) == "rebase"
    brief = render_brief(resumed, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert "src/parser.py" in prose
    assert "keep main's side in src/parser.py" in prose
    assert "Ruling: /go" in prose
    assert go_url in prose
    assert "Decided" not in prose
    assert '"decisions"' not in job_data
    assert "src/parser.py" not in job_data


@pytest.mark.parametrize("reply", ["**Max's words**\n> Go.", "Go."], ids=["quoted-go", "bare-go-no-url"])
def test_resumed_rebase_with_quoted_go_or_missing_url_conveys_question_and_ruling(
    tmp_path: Path, reply: str
) -> None:
    question = "Keep upstream timeout and combine both license entries?"
    flow, _ = conflicted(tmp_path, QUESTIONS + question + "\n")
    flow.add("121", ANSWERS.replace("Keep main's side.", reply), "grok-login")
    if reply.startswith("**Max's words**"):
        flow.comments[-1] = replace(
            flow.comments[-1], url="https://github.com/owner/repo/pull/42#issuecomment-121"
        )
    flow.dispatcher.process(flow.snapshot())

    resumed = flow.finish("claude")
    brief = render_brief(resumed, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert question in prose
    assert "Ruling: Go." in prose
    assert "Decided" not in prose
    assert '"decisions"' not in job_data
    assert question not in job_data


@pytest.mark.parametrize("mode", ["answers-go", "slash-go"])
def test_resumed_rebase_with_edited_go_does_not_leak_decision(tmp_path: Path, mode: str) -> None:
    question = "Keep main's side in src/parser.py?"
    flow, _ = conflicted(tmp_path, QUESTIONS + question + "\n")
    comment_url = "https://github.com/owner/repo/pull/42#issuecomment-123"
    if mode == "slash-go":
        approvals = Approvals(app_trust=True, logins=frozenset({"max-login"}))
        flow.dispatcher.approvals = approvals
        flow.dispatcher.holds.approvals = approvals
        flow.add("123", "/go", "max-login")
    else:
        flow.add("123", ANSWERS.replace("Keep main's side.", "Go."), "grok-login")
    flow.comments[-1] = replace(flow.comments[-1], url=comment_url)
    flow.dispatcher.process(flow.snapshot())

    resumed = flow.finish("claude")
    detail = detail_of(resumed)
    detail["evidence"]["instructions"]["prose"] = None
    edited_job = replace(resumed, request=replace(resumed.request, detail=json.dumps(detail)))
    brief = render_brief(edited_job, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert f"read it at {comment_url}" in prose
    assert question not in brief
    assert "Ruling:" not in brief
    assert "Decided" not in prose
    assert '"decisions"' not in job_data


@pytest.mark.parametrize(
    ("action", "extra", "cause", "prose_text", "choice"),
    [
        ("fix", {"kind": "merge-only"}, "answers", "Go.", "Go."),
        ("fix", {"kind": "merge-only"}, "extra-round", "", "/go"),
        ("update-from-main", {}, "answers", "Go.", "Go."),
        ("update-from-main", {}, "go", "", "/go"),
    ],
    ids=[
        "fix-merge-only-answers-go",
        "fix-merge-only-slash-go",
        "update-from-main-answers-go",
        "update-from-main-slash-go",
    ],
)
def test_resumed_merge_only_with_go_conveys_question_and_ruling(
    action: str,
    extra: dict[str, object],
    cause: str,
    prose_text: str,
    choice: str,
) -> None:
    comment_url = "https://github.com/owner/repo/pull/42#issuecomment-124"
    question = "Conflicts in `src/parser.py`. Keep main's side in src/parser.py?"
    detail = {
        **extra,
        "action": action,
        "base_branch": "main",
        "gitBranchName": "factory/issue-42",
        "head": HEADS[1],
        "pr_number": "42",
        "resume": True,
        "decisions": [
            {
                "question": question,
                "options": [],
                "choice": choice,
                "answerer": "max-login",
                "answered_at": 1700000000,
                "url": comment_url,
                "answer_id": "124",
                "position": 0,
            }
        ],
        "evidence": {
            "instructions": {
                "cause": cause,
                "prose": prose_text,
                "url": comment_url,
                "prior_instruction": None,
                "plan_attempt": None,
                "retry_of": None,
                "findings": [],
            }
        },
    }
    job = Job(
        id="job-merge-go-resume",
        dedupe_key="k",
        request=JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action=action,
            recipient="claude",
            source_comment_id="124",
            timeout_seconds=3600,
            head=HEADS[1],
            detail=json.dumps(detail),
        ),
        state="running",
        created_at=0.0,
        last_activity_at=0.0,
        finished_at=None,
        handoff_comment_id=None,
    )
    assert brief_kind(job) == "merge-only"
    brief = render_brief(job, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert question in prose
    assert f"Ruling: {choice}" in prose
    assert comment_url in prose
    assert "Decided" not in prose
    assert '"decisions"' not in job_data
    assert question not in job_data


@pytest.mark.parametrize("mode", ["answers-go", "slash-go"])
def test_resumed_rebase_with_questions_heading_keeps_preceding_proposal(
    tmp_path: Path, mode: str
) -> None:
    question = (
        "Conflicts in `src/parser.py`. I propose keeping upstream rounding.\n\n"
        "**Questions**\nMay I apply this conflict resolution?"
    )
    flow, _ = conflicted(tmp_path, QUESTIONS + question + "\n")
    comment_url = "https://github.com/owner/repo/pull/42#issuecomment-121"
    if mode == "slash-go":
        approvals = Approvals(app_trust=True, logins=frozenset({"max-login"}))
        flow.dispatcher.approvals = approvals
        flow.dispatcher.holds.approvals = approvals
        flow.add("121", "/go", "max-login")
        expected_ruling = "Ruling: /go"
    else:
        flow.add("121", ANSWERS.replace("Keep main's side.", "Go."), "grok-login")
        expected_ruling = "Ruling: Go."
    flow.comments[-1] = replace(flow.comments[-1], url=comment_url)
    flow.dispatcher.process(flow.snapshot())

    resumed = flow.finish("claude")
    brief = render_brief(resumed, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert "src/parser.py" in prose
    assert "upstream rounding" in prose
    assert "May I apply this conflict resolution?" in prose
    assert expected_ruling in prose
    assert comment_url in prose
    assert "Decided" not in prose
    assert '"decisions"' not in job_data
    assert "upstream rounding" not in job_data


@pytest.mark.parametrize(
    "mode",
    ["plain-option", "paired-option", "slash-go-option"],
)
def test_resumed_rebase_with_option_choice_keeps_question_and_options(
    tmp_path: Path, mode: str
) -> None:
    question = (
        "Conflicts in `src/parser.py`.\n\n"
        "**Questions**\n"
        "Which resolution for `src/parser.py`?\n"
        "- A: keep upstream rounding\n"
        "- B: keep PR truncation"
    )
    flow, _ = conflicted(tmp_path, QUESTIONS + question + "\n")
    comment_url = "https://github.com/owner/repo/pull/42#issuecomment-125"
    if mode == "slash-go-option":
        approvals = Approvals(app_trust=True, logins=frozenset({"max-login"}))
        flow.dispatcher.approvals = approvals
        flow.dispatcher.holds.approvals = approvals
        flow.add("125", "/go\nB.", "max-login")
    elif mode == "paired-option":
        flow.add("125", answers_for([("Which resolution for `src/parser.py`?", "B.")]), "grok-login")
    else:
        flow.add("125", ANSWERS.replace("Keep main's side.", "B."), "grok-login")
    flow.comments[-1] = replace(flow.comments[-1], url=comment_url)
    flow.dispatcher.process(flow.snapshot())

    resumed = flow.finish("claude")
    brief = render_brief(resumed, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert "src/parser.py" in prose
    assert "A: keep upstream rounding" in prose
    assert "B: keep PR truncation" in prose
    assert "Ruling: B." in prose
    assert comment_url in prose
    assert "Decided" not in prose
    assert '"decisions"' not in job_data
    assert "keep PR truncation" not in job_data


def test_resumed_rebase_paused_twice_retains_both_rulings_and_scopes_to_current_rebase(
    tmp_path: Path,
) -> None:
    flow = Flow(tmp_path)
    assert flow.go() == "queued-build"
    flow.finish("claude", "build-q-1")
    assert (
        flow.post("build-q-1", QUESTIONS + "Which export format ships first?\n", "claude-login")
        == "waiting-max"
    )
    assert (
        flow.post(
            "build-a-1",
            ANSWERS.replace("Keep main's side.", "CSV only for build."),
            "grok-login",
        )
        == "resumed-build"
    )
    flow.finish("claude", f"ready-{HEADS[1][:6]}")
    assert flow.ready(HEADS[1]) == "queued-review"
    flow.finish("codex", "review-held")

    assert flow.post("rebase-1", REBASE, "grok-login") == "queued-rebase"
    flow.finish("claude", "conflict-1")
    q1 = (
        "Conflicts in `src/parser.py`. I propose keeping upstream rounding.\n\n"
        "**Questions**\nMay I apply this conflict resolution?"
    )
    assert flow.post("conflict-1", QUESTIONS + q1 + "\n", "claude-login") == "waiting-max"
    url1 = "https://github.com/owner/repo/pull/42#issuecomment-201"
    flow.add("201", ANSWERS.replace("Keep main's side.", "Go."), "grok-login")
    flow.comments[-1] = replace(flow.comments[-1], url=url1)
    flow.dispatcher.process(flow.snapshot())
    flow.finish("claude", "conflict-2")

    q2 = (
        "Conflicts in `src/retry.py`.\n"
        "- A: keep main's backoff\n"
        "- B: keep PR's jitter"
    )
    assert flow.post("conflict-2", QUESTIONS + q2 + "\n", "claude-login") == "waiting-max"
    url2 = "https://github.com/owner/repo/pull/42#issuecomment-202"
    flow.add("202", ANSWERS.replace("Keep main's side.", "B."), "grok-login")
    flow.comments[-1] = replace(flow.comments[-1], url=url2)
    flow.dispatcher.process(flow.snapshot())

    resumed_second = flow.finish("claude", f"ready-{HEADS[2][:6]}")
    brief = render_brief(resumed_second, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert "src/parser.py" in prose
    assert "upstream rounding" in prose
    assert "Ruling: Go." in prose
    assert "src/retry.py" in prose
    assert "A: keep main's backoff" in prose
    assert "B: keep PR's jitter" in prose
    assert "Ruling: B." in prose
    assert prose.index("upstream rounding") < prose.index("keep PR's jitter")
    assert url1 in prose and url2 in prose
    assert "CSV only for build." not in brief
    assert "Decided" not in prose
    assert '"decisions"' not in job_data

    assert flow.ready(HEADS[2]) == "queued-review"
    flow.finish("codex", "review-held-2")
    assert flow.post("rebase-2", REBASE, "grok-login") == "queued-rebase"
    flow.finish("claude", "conflict-3")
    q3 = "Conflicts in `src/new.py`. I propose keeping PR's schema.\n\n**Questions**\nProceed?"
    assert flow.post("conflict-3", QUESTIONS + q3 + "\n", "claude-login") == "waiting-max"
    url3 = "https://github.com/owner/repo/pull/42#issuecomment-203"
    flow.add("203", ANSWERS.replace("Keep main's side.", "Go."), "grok-login")
    flow.comments[-1] = replace(flow.comments[-1], url=url3)
    flow.dispatcher.process(flow.snapshot())

    next_rebase_resumed = flow.finish("claude")
    next_brief = render_brief(next_rebase_resumed, bot="claude-bot", context=None)
    next_prose, _, next_job_data = next_brief.partition("## Job data\n")
    assert "src/new.py" in next_prose
    assert "PR's schema" in next_prose
    assert "Ruling: Go." in next_prose
    assert "upstream rounding" not in next_brief
    assert "keep PR's jitter" not in next_brief
    assert "CSV only for build." not in next_brief
    assert '"decisions"' not in next_job_data


def test_resumed_rebase_bare_slash_go_survives_auto_and_manual_retry(tmp_path: Path) -> None:
    question = (
        "Conflicts in `src/parser.py`. I propose keeping upstream rounding.\n\n"
        "**Questions**\nMay I apply this conflict resolution?"
    )
    flow, _ = conflicted(tmp_path, QUESTIONS + question + "\n")
    approvals = Approvals(app_trust=True, logins=frozenset({"max-login", "grok-login"}))
    flow.dispatcher.approvals = approvals
    flow.dispatcher.holds.approvals = approvals
    go_url = "https://github.com/owner/repo/pull/42#issuecomment-301"
    flow.add("301", "/go", "max-login")
    flow.comments[-1] = replace(flow.comments[-1], url=go_url)
    flow.dispatcher.process(flow.snapshot())

    first = flow.queue.claim("claude")
    assert first is not None and first.request.attempt == 1
    first_brief = render_brief(first, bot="claude-bot", context=None)
    assert "src/parser.py" in first_brief
    assert "upstream rounding" in first_brief
    assert "Ruling: /go" in first_brief
    assert "edited after it was posted" not in first_brief

    flow.queue.finish(first.id, owner="claude", handoff_comment_id=None)
    flow.dispatcher.reconcile_jobs()
    auto_retry = flow.queue.claim("claude")
    assert auto_retry is not None and auto_retry.request.attempt == 2
    auto_brief = render_brief(auto_retry, bot="claude-bot", context=None)
    assert "src/parser.py" in auto_brief
    assert "upstream rounding" in auto_brief
    assert "Ruling: /go" in auto_brief
    assert "edited after it was posted" not in auto_brief

    flow.queue.finish(auto_retry.id, owner="claude", handoff_comment_id=None)
    flow.dispatcher.reconcile_jobs()
    assert flow.state()["stuck"] == 1

    assert (
        flow.post("retry-302", RETRY.format(reason="Max: runner repaired."), "grok-login")
        == "queued-retry-fix"
    )
    manual_retry = flow.queue.claim("claude")
    assert manual_retry is not None
    assert detail_of(manual_retry)["evidence"]["instructions"]["prose"] == ""
    manual_brief = render_brief(manual_retry, bot="claude-bot", context=None)
    prose, _, job_data = manual_brief.partition("## Job data\n")
    assert "src/parser.py" in prose
    assert "upstream rounding" in prose
    assert "May I apply this conflict resolution?" in prose
    assert "Ruling: /go" in prose
    assert go_url in prose
    assert "edited after it was posted" not in prose
    assert "Decided" not in prose
    assert '"decisions"' not in job_data
    assert "upstream rounding" not in job_data


def test_resumed_rebase_edited_bare_slash_go_stays_edited_on_manual_retry(tmp_path: Path) -> None:
    question = (
        "Conflicts in `src/parser.py`. I propose keeping upstream rounding.\n\n"
        "**Questions**\nMay I apply this conflict resolution?"
    )
    flow, _ = conflicted(tmp_path, QUESTIONS + question + "\n")
    approvals = Approvals(app_trust=True, logins=frozenset({"max-login", "grok-login"}))
    flow.dispatcher.approvals = approvals
    flow.dispatcher.holds.approvals = approvals
    go_url = "https://github.com/owner/repo/pull/42#issuecomment-305"
    flow.add("305", "/go", "max-login")
    flow.comments[-1] = replace(flow.comments[-1], url=go_url)
    flow.dispatcher.process(flow.snapshot())

    fail_once_through_t6(flow.dispatcher, flow.queue, times=2)
    assert flow.state()["stuck"] == 1
    with flow.queue.connect() as connection:
        row = connection.execute(
            "SELECT id, detail FROM jobs WHERE action = 'fix' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        edited = json.loads(job_detail.load_row(connection, row["id"], row["detail"]) or "{}")
        edited["evidence"]["instructions"]["prose"] = None
        inline, spill = job_detail.split(json.dumps(edited))
        if spill is not None:
            job_detail.write(job_detail.root(connection), row["id"], spill)
        connection.execute("UPDATE jobs SET detail = ? WHERE id = ?", (inline, row["id"]))
    assert (
        flow.post("retry-306", RETRY.format(reason="Max: runner repaired."), "grok-login")
        == "queued-retry-fix"
    )
    manual_retry = flow.queue.claim("claude")
    assert manual_retry is not None
    assert detail_of(manual_retry)["evidence"]["instructions"]["prose"] is None
    brief = render_brief(manual_retry, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert f"read it at {go_url}" in prose
    assert "edited after it was posted" in prose
    assert "upstream rounding" not in brief
    assert "Ruling:" not in brief
    assert "Decided" not in prose
    assert '"decisions"' not in job_data


def test_resumed_merge_only_with_questions_heading_options_and_replay() -> None:
    url1 = "https://github.com/owner/repo/pull/42#issuecomment-401"
    url2 = "https://github.com/owner/repo/pull/42#issuecomment-402"
    q1 = (
        "Conflicts in `src/parser.py`. I propose keeping upstream rounding.\n\n"
        "**Questions**\nMay I apply this conflict resolution?"
    )
    q2 = (
        "Conflicts in `src/retry.py`.\n"
        "- A: keep main's backoff\n"
        "- B: keep PR's jitter"
    )
    detail = {
        "kind": "merge-only",
        "action": "fix",
        "base_branch": "main",
        "gitBranchName": "factory/issue-42",
        "head": HEADS[1],
        "pr_number": "42",
        "resume": True,
        "resume_answer_ids": ["401", "402"],
        "decisions": [
            {
                "question": "Which export format?",
                "options": [],
                "choice": "CSV only.",
                "answerer": "grok-login",
                "answered_at": 1700000000,
                "url": "https://github.com/owner/repo/pull/42#issuecomment-400",
                "answer_id": "400",
                "position": 0,
            },
            {
                "question": q1,
                "options": [],
                "choice": "/go",
                "answerer": "max-login",
                "answered_at": 1700000100,
                "url": url1,
                "answer_id": "401",
                "position": 0,
            },
            {
                "question": q2,
                "options": ["A: keep main's backoff", "B: keep PR's jitter"],
                "choice": "B.",
                "answerer": "grok-login",
                "answered_at": 1700000200,
                "url": url2,
                "answer_id": "402",
                "position": 0,
            },
        ],
        "evidence": {
            "instructions": {
                "cause": "answers",
                "prose": "B.",
                "url": url2,
                "prior_instruction": None,
                "plan_attempt": None,
                "retry_of": None,
                "findings": [],
            }
        },
    }
    job = Job(
        id="job-merge-replay",
        dedupe_key="k",
        request=JobRequest(
            repo="owner/repo",
            ticket_id="42",
            action="fix",
            recipient="claude",
            source_comment_id="402",
            timeout_seconds=3600,
            head=HEADS[1],
            detail=json.dumps(detail),
        ),
        state="running",
        created_at=0.0,
        last_activity_at=0.0,
        finished_at=None,
        handoff_comment_id=None,
    )
    brief = render_brief(job, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert "src/parser.py" in prose
    assert "upstream rounding" in prose
    assert "Ruling: /go" in prose
    assert "src/retry.py" in prose
    assert "A: keep main's backoff" in prose
    assert "B: keep PR's jitter" in prose
    assert "Ruling: B." in prose
    assert "CSV only." not in brief
    assert "Decided" not in prose
    assert '"decisions"' not in job_data


def test_resumed_rebase_edited_second_pause_keeps_first_ruling_without_leaking_second(
    tmp_path: Path,
) -> None:
    q1 = (
        "Conflicts in `src/parser.py`. I propose keeping upstream rounding.\n\n"
        "**Questions**\nMay I apply this conflict resolution?"
    )
    flow, _ = conflicted(tmp_path, QUESTIONS + q1 + "\n")
    url1 = "https://github.com/owner/repo/pull/42#issuecomment-411"
    flow.add("411", ANSWERS.replace("Keep main's side.", "Go."), "grok-login")
    flow.comments[-1] = replace(flow.comments[-1], url=url1)
    flow.dispatcher.process(flow.snapshot())
    flow.finish("claude", "conflict-2")

    q2 = (
        "Conflicts in `src/retry.py`.\n"
        "- A: keep main's backoff\n"
        "- B: keep PR's jitter"
    )
    assert flow.post("conflict-2", QUESTIONS + q2 + "\n", "claude-login") == "waiting-max"
    url2 = "https://github.com/owner/repo/pull/42#issuecomment-412"
    flow.add("412", ANSWERS.replace("Keep main's side.", "B."), "grok-login")
    flow.comments[-1] = replace(flow.comments[-1], url=url2)
    flow.dispatcher.process(flow.snapshot())

    resumed = flow.finish("claude")
    detail = detail_of(resumed)
    detail["evidence"]["instructions"]["prose"] = None
    edited_job = replace(resumed, request=replace(resumed.request, detail=json.dumps(detail)))
    brief = render_brief(edited_job, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert f"read it at {url2}" in prose
    assert "edited after it was posted" in prose
    assert "src/retry.py" not in brief
    assert "keep PR's jitter" not in brief
    assert "Ruling: B." not in brief
    assert "src/parser.py" in prose
    assert "upstream rounding" in prose
    assert "Ruling: Go." in prose
    assert url1 in prose
    assert "Decided" not in prose
    assert '"decisions"' not in job_data


def test_update_from_main_paused_twice_retains_both_rulings_via_dispatcher(tmp_path: Path) -> None:
    board, pr = approved(tmp_path, "handoff")
    pr.conflict()
    board.poll()

    first_update = board.claim("claude")
    assert first_update.request.action == "update-from-main"
    board.queue.finish(first_update.id, owner="claude", handoff_comment_id="conflict-1")

    q1 = (
        "Conflicts in `src/parser.py`. I propose keeping upstream rounding.\n\n"
        "**Questions**\nMay I apply this conflict resolution?"
    )
    board.post(pr, "conflict-1", QUESTIONS + q1 + "\n", "claude-login")
    board.poll()
    assert board.outcome("conflict-1") == "waiting-max"

    url1 = "https://github.com/owner/repo/pull/42#issuecomment-501"
    board.post(pr, "501", ANSWERS.replace("Keep main's side.", "Go."), "grok-login")
    pr.comments[-1] = replace(pr.comments[-1], url=url1)
    board.poll()
    assert board.outcome("501") == "resumed-update-from-main"

    second_update = board.claim("claude")
    assert second_update.request.action == "update-from-main"
    board.queue.finish(second_update.id, owner="claude", handoff_comment_id="conflict-2")

    q2 = (
        "Conflicts in `src/retry.py`.\n"
        "- A: keep main's backoff\n"
        "- B: keep PR's jitter"
    )
    board.post(pr, "conflict-2", QUESTIONS + q2 + "\n", "claude-login")
    board.poll()
    assert board.outcome("conflict-2") == "waiting-max"

    url2 = "https://github.com/owner/repo/pull/42#issuecomment-502"
    board.post(pr, "502", ANSWERS.replace("Keep main's side.", "B."), "grok-login")
    pr.comments[-1] = replace(pr.comments[-1], url=url2)
    board.poll()
    assert board.outcome("502") == "resumed-update-from-main"

    resumed = board.claim("claude")
    assert resumed.request.action == "update-from-main"
    assert brief_kind(resumed) == "merge-only"
    assert detail_of(resumed)["resume_answer_ids"] == ["501", "502"]
    brief = render_brief(resumed, bot="claude-bot", context=None)
    prose, _, job_data = brief.partition("## Job data\n")
    assert "src/parser.py" in prose
    assert "upstream rounding" in prose
    assert "Ruling: Go." in prose
    assert "src/retry.py" in prose
    assert "A: keep main's backoff" in prose
    assert "B: keep PR's jitter" in prose
    assert "Ruling: B." in prose
    assert prose.index("upstream rounding") < prose.index("keep PR's jitter")
    assert url1 in prose and url2 in prose
    assert "Decided" not in prose
    assert '"decisions"' not in job_data
    assert "upstream rounding" not in job_data
