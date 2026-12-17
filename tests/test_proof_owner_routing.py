from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.qa import Wait
from lib.dispatch.shared_rules import STOP_OPTIONS
from lib.dispatcher import CIResult, FailedCheck, RetryableStateError
from lib.queue import Job
from tests.qa_support import qa_config
from tests.test_approver_credential import MAX, AppFlow, grok_wakes
from tests.test_dispatcher import VERDICT, comment, handled_outcome, job_count
from tests.test_repeat import decisions
from tests.test_rounds_and_caps import APPROVE, HEADS, round_of
from tests.test_slash_go import jobs
from tests.test_unsatisfiable_criterion import revise

pytestmark = pytest.mark.job_bound

BRIEF = """<!-- orch:v1 kind=brief from=grok-bot role=orchestrator -->
## Acceptance criteria
- Open the mobile menu.
- Close the mobile menu.
- Touch targets measure at least 44px.
- The desktop layout is unchanged at 1280px.

### QA criteria
- ac-1
- ac-2
"""
FINDING = (
    "1. [blocking] f-1. Owner: brief. Rule: ac-3 and ac-4 need Owner: qa instead of Owner: review. "
    "Only the orchestrator can change the QA list."
)
VERDICT_BODY = """- ac-1: met. Owner: qa. Mobile run opened the menu.
- ac-2: met. Owner: qa. Mobile run closed the menu.
- ac-3: met. Owner: review. Browser test measured 44px targets.
- ac-4: met. Owner: review. Screenshot matched at 1280px.

""" + FINDING


def finish(flow: AppFlow, recipient: str, handoff: str) -> Job:
    job = flow.queue.claim(recipient)
    assert job is not None
    flow.queue.finish(job.id, owner=recipient, handoff_comment_id=handoff)
    return job


def first_review(tmp_path: Path) -> AppFlow:
    flow = AppFlow(tmp_path, enabled=True)
    flow.comments.append(comment("brief", BRIEF, author="grok-login", created_at=flow.now[0]))
    assert flow.go("go") == "queued-build"
    finish(flow, "claude", f"ready-{HEADS[1][:6]}")
    assert flow.ready(HEADS[1]) == "queued-review"
    finish(flow, "codex", "dispute")
    return flow


def test_replay_4461_owner_dispute_parks_without_a_fix_job(tmp_path: Path) -> None:
    flow = first_review(tmp_path)
    fixes = job_count(flow.queue, "fix")

    assert revise(flow, "1/3", "dispute", " ac=met", VERDICT_BODY) == "waiting-max-unsat"

    state = flow.state()
    assert (state["workflow_state"], state["review_round"]) == ("waiting-max", 0)
    assert (state["paused_action"], state["paused_recipient"]) == ("review", "codex")
    assert (state["paused_head"], state["paused_question_id"]) == (flow.head, "dispute")
    assert job_count(flow.queue, "fix") == fixes
    with flow.queue.connect() as connection:
        event = connection.execute(
            "SELECT outcome, finding_ids FROM review_events WHERE comment_id = 'dispute'"
        ).fetchone()
    assert (event["outcome"], json.loads(event["finding_ids"])) == ("waiting-max-unsat", ["f-1"])
    [wake] = grok_wakes(flow, "clarify")
    detail = json.loads(wake["detail"])
    assert detail["detail"].startswith("criterion-unsatisfiable: f-1 (brief-only): Owner: brief.")
    assert detail["detail"].endswith(", comment:dispute")
    assert f"> {FINDING}" in detail["question"]
    for option in STOP_OPTIONS["unsat"]:
        assert option.name in detail["question"]


@pytest.mark.parametrize(
    "other",
    [
        "2. [blocking] Rule: lib/menu.py:42 crashes on empty items.",
        "| Finding | Detail |\n| --- | --- |\n| [blocking] | Fix the crash. |",
        "2. [blocking] f-1-extra. Rule: Fix the crash.",
        "- **ac-2:** unverified. Missing QA evidence.",
        "- **ac-3:** unsatisfiable.",
        "- `ac-3:` unmet.",
    ],
)
def test_other_blockers_require_a_fix(tmp_path: Path, other: str) -> None:
    flow = first_review(tmp_path)
    body = f"{FINDING}\n\n{other}"

    assert revise(flow, "1/3", "dispute", " ac=met", body) == "queued-review-fix"
    assert job_count(flow.queue, "fix") == 1
    assert not grok_wakes(flow, "clarify")


@pytest.mark.parametrize(
    "body",
    [
        "1. [blocking] f-1. **Owner**: brief. Rule: ac-3 needs Owner: qa.",
        "| Finding | Owner | Rule |\n| --- | --- | --- |\n| [blocking] f-1 | Owner: brief | ac-3 needs Owner: qa. |",
    ],
)
def test_markdown_brief_owner_requests_clarification(tmp_path: Path, body: str) -> None:
    flow = first_review(tmp_path)

    assert revise(flow, "1/3", "dispute", " ac=met", body) == "waiting-max-unsat"
    assert job_count(flow.queue, "fix") == 0
    [wake] = grok_wakes(flow, "clarify")
    assert "ac-3 needs Owner: qa." in json.loads(wake["detail"])["detail"]


@pytest.mark.parametrize(
    ("ci", "retry", "state", "outcome"),
    [
        ("success", "failure", "waiting-max", "waiting-max-unsat"),
        ("failure", "success", "fixing", "queued-review-fix"),
        ("success", "qa-running", "waiting-max", "waiting-max-unsat"),
    ],
)
def test_label_retry_uses_committed_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ci: str, retry: str, state: str, outcome: str
) -> None:
    flow = first_review(tmp_path)
    flow.factory = replace(flow.factory, start_before_ci=True)
    flow.ci = ci
    actions = flow.dispatcher.review_actions
    actions.state_failures.add(("owner/repo", state))
    with pytest.raises(RetryableStateError):
        revise(flow, "1/3", "dispute", " ac=met", VERDICT_BODY)
    assert flow.state()["workflow_state"] == state

    actions.state_failures.clear()
    actions.states.clear()
    if retry == "qa-running":
        monkeypatch.setattr(flow.dispatcher.qa, "gate", lambda *args, **kwargs: Wait("revise-qa-running"))
    else:
        flow.ci = retry
    flow.dispatcher.process(flow.snapshot())

    assert actions.states == [state]
    assert handled_outcome(flow.queue, "dispute") == outcome
    assert flow.state()["workflow_state"] == state
    assert job_count(flow.queue, "fix") == int(state == "fixing")
    assert len(grok_wakes(flow, "clarify")) == int(state == "waiting-max")


def test_an_owner_dispute_never_grants_approval(tmp_path: Path) -> None:
    flow = first_review(tmp_path)
    assert revise(flow, "1/3", "dispute", " ac=met", VERDICT_BODY) == "waiting-max-unsat"
    assert flow.state()["approved_head"] is None
    assert flow.post("unauthorized", "/go", "claude-login") == "go-not-from-approver"
    assert flow.state()["workflow_state"] == "waiting-max"

    assert flow.post("change", "/go\nAdd ac-3 and ac-4 to QA criteria.", MAX) == "resumed-review"

    review = finish(flow, "codex", "approve")
    assert (review.request.head, round_of(review)) == (flow.head, "1/3")
    state = flow.state()
    assert (state["workflow_state"], state["approved_head"]) == ("review", None)
    assert flow.dispatcher.review_actions.merges == []
    [decision] = decisions(flow)
    assert f"> {FINDING}" in decision["question"]
    assert decision["choice"].startswith("Change the criterion")
    assert flow.post("approve", APPROVE.format(round="1/3", head=flow.head), "codex-login") == "merged"


def _red_ci(flow: AppFlow) -> str:
    flow.factory = replace(flow.factory, start_before_ci=True)
    flow.ci = "failure"
    return ""


def _failed_qa(flow: AppFlow) -> str:
    flow.factory = replace(flow.factory, qa=qa_config(gate="block"))
    flow.comments.append(
        comment("qa-fail-1", "| qa-1 | Open mobile menu | Failed |\n", author="grok-login", created_at=flow.now[0])
    )
    with flow.queue.connect() as connection:
        connection.execute(
            """
            INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm,
                                 state, result, comment_id, started_at)
            VALUES ('qa-run-1', 'owner/repo', '42', ?, 1, 'none', 'claude-cloud', 'primary',
                    'reported', 'FAIL', 'qa-fail-1', ?)
            """,
            (flow.head, flow.now[0]),
        )
    return ""


@pytest.mark.parametrize(
    ("defect", "qa_failed"),
    [
        (lambda flow: "\n2. [blocking] f-2. Rule: Mobile menu never closes on Escape. lib/menu.py:42.", []),
        (_red_ci, []),
        (_failed_qa, ["qa-1"]),
    ],
    ids=["code-finding", "red-ci", "qa-failed"],
)
def test_a_real_defect_beside_the_dispute_reaches_the_builder(
    tmp_path: Path, defect: Callable[[AppFlow], str], qa_failed: list[str]
) -> None:
    flow = first_review(tmp_path)
    fixes = job_count(flow.queue, "fix")

    assert revise(flow, "1/3", "dispute", " ac=met", VERDICT_BODY + defect(flow)) == "queued-review-fix"

    state = flow.state()
    assert (state["workflow_state"], state["review_round"]) == ("fixing", 1)
    assert job_count(flow.queue, "fix") == fixes + 1
    assert not grok_wakes(flow, "clarify")
    with flow.queue.connect() as connection:
        event = connection.execute(
            "SELECT qa_failed FROM review_events WHERE comment_id = 'dispute'"
        ).fetchone()
        [detail] = connection.execute("SELECT detail FROM jobs WHERE action = 'fix'").fetchall()
    assert json.loads(event["qa_failed"] or "[]") == qa_failed
    assert bool(json.loads(detail["detail"]).get("qa_findings")) == bool(qa_failed)


UNMET_BODY = "- ac-4: unverified. Owner: review. Missing 1280px screenshot.\n\n" + FINDING


def test_an_unmet_proof_gap_holds_until_resolved(tmp_path: Path) -> None:
    flow = first_review(tmp_path)

    assert revise(flow, "1/3", "dispute", " ac=unmet", UNMET_BODY) == "queued-review-fix"
    state = flow.state()
    assert (state["workflow_state"], state["approved_head"]) == ("fixing", None)
    assert not grok_wakes(flow, "clarify")
    with flow.queue.connect() as connection:
        event = connection.execute(
            "SELECT finding_ids FROM review_events WHERE comment_id = 'dispute'"
        ).fetchone()
    assert "ac-4" in json.loads(event["finding_ids"])

    finish(flow, "claude", f"ready-{HEADS[2][:6]}")
    assert flow.ready(HEADS[2]) == "queued-review"
    finish(flow, "codex", "review-2")
    assert revise(flow, "2/3", "review-2", " ac=unmet", UNMET_BODY) == "waiting-max-repeat"
    state = flow.state()
    assert (state["workflow_state"], state["approved_head"]) == ("waiting-max", None)
    assert flow.dispatcher.review_actions.merges == []

    fixes = job_count(flow.queue, "fix")
    assert flow.post("go-max", "/go", MAX) == "resumed-fix"
    assert job_count(flow.queue, "fix") == fixes + 1
    finish(flow, "claude", f"ready-{HEADS[3][:6]}")
    assert flow.ready(HEADS[3]) == "queued-review"
    finish(flow, "codex", "review-3")
    assert flow.post("review-3", APPROVE.format(round="3/3", head=flow.head), "codex-login") == "merged"


@pytest.mark.parametrize(("head", "round_text"), [(HEADS[0], "1/3"), (HEADS[1], "2/3")], ids=["head", "round"])
def test_stale_brief_revise_cannot_start_a_rerun(tmp_path: Path, head: str, round_text: str) -> None:
    flow = first_review(tmp_path)
    flow.factory = replace(flow.factory, start_before_ci=True, rule_engine="on")
    reruns = []
    flow.dispatcher.ci_rerun = lambda repo, runs: reruns.extend(runs) or "requested"
    header = VERDICT.format(round=round_text, head=head, verdict="REVISE", risk="high")
    body = header.replace(" -->", " ac=met -->") + VERDICT_BODY
    flow.comments.append(comment("dispute", body, author="codex-login", created_at=flow.now[0] + 1))
    red = CIResult("failure", failed=(FailedCheck("pytest", "777", "61"),))
    ticket = replace(flow.snapshot(), ci={flow.head: red})
    flow.dispatcher.process(ticket)
    flow.dispatcher.process(ticket)

    assert handled_outcome(flow.queue, "dispute") == "stale-revise"
    assert reruns == []
    assert flow.state()["review_round"] == 0
    assert job_count(flow.queue, "fix") == 0
    assert not grok_wakes(flow, "clarify")
    with flow.queue.connect() as connection:
        assert not connection.execute("SELECT 1 FROM engine_decisions").fetchone()


def test_a_repeated_poll_emits_one_request(tmp_path: Path) -> None:
    flow = first_review(tmp_path)
    assert revise(flow, "1/3", "dispute", " ac=met", VERDICT_BODY) == "waiting-max-unsat"
    before = jobs(flow)

    flow.dispatcher.process(flow.snapshot())
    flow.dispatcher.process(flow.snapshot())

    assert jobs(flow) == before
    assert len(grok_wakes(flow, "clarify")) == 1
    assert job_count(flow.queue, "fix") == 0
    assert flow.state()["workflow_state"] == "waiting-max"
