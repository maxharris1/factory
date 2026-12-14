from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.dispatch.qa import Wait
from lib.dispatch.shared_rules import STOP_OPTIONS
from lib.dispatcher import RetryableStateError
from lib.queue import Job
from tests.test_approver_credential import MAX, AppFlow, grok_wakes
from tests.test_dispatcher import comment, handled_outcome, job_count
from tests.test_repeat import decisions
from tests.test_rounds_and_caps import APPROVE, HEADS, round_of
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
