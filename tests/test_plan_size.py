from __future__ import annotations

import hashlib
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from lib.brief import render_brief
from lib.dashboard import _over_size
from lib.evidence import TEXT_LIMIT
from lib.dispatch.plan import _split_child_risk
from lib.factory_md import HoldConfig, effective_estimate, padded_estimate, parse_factory_context
from lib.feeder import parse_intake
from lib.dispatcher import Dispatcher
from lib.dispatch.types import AlreadyMergedShip, RetryableStateError, TrackedTicket
from lib.followups import (
    Breakdown,
    SplitPart,
    has_marker,
    plan_breakdown,
    proposed_split,
    split_link_marker,
    split_parts,
)
from lib.handoff import plan_deletions, plan_estimate
from lib.queue import Job
from tests.test_approver_credential import APP_BOT, MAX, grok_wakes
from tests.test_brief import FACTORY_MD, FACTORY_ROOT
from tests.test_brief import job as brief_job
from tests.test_dispatcher import ANSWERS, GO, comment, handled_outcome, job_count
from tests.test_followup_findings import FollowupActions
from tests.test_resume_plan import PR, ResumeFlow
from tests.test_rounds_and_caps import HEADS

SPLIT = "## Proposed split\n1. `brief half` (ac-1, ac-2): about 200 lines.\n2. `dispatch half` (ac-3): about 300 lines.\n"
PLAN_BODY = f"## Plan\n- ac-1: the brief. Proof: a snapshot.\n\n{SPLIT}\n## Out of scope\nNothing.\n"


def estimated(estimate: int, body: str = PLAN_BODY) -> str:
    return f"Estimate: {estimate}\n\n{body}"


def plan_header(fields: str, plan_round: int = 1) -> str:
    return f"<!-- orch:v1 kind=plan from=claude-bot role=builder round={plan_round}/2 {fields} -->\n"


def brief(criteria: int, pad: str = "") -> str:
    items = "".join(f"- Criterion {n}.{pad}\n" for n in range(1, criteria + 1))
    return f"<!-- orch:v1 kind=brief from=grok-bot role=orchestrator -->\n## Acceptance criteria\n{items}"


class SizeFlow(ResumeFlow):
    def __init__(
        self,
        tmp_path: Path,
        *,
        criteria: int = 2,
        max_lines: int = 400,
        max_criteria: int = 5,
        padding_factor: float = 1.6,
        pad: str = "",
    ):
        super().__init__(tmp_path, enabled=True)
        self.factory = replace(
            self.factory,
            plan_max_lines=max_lines,
            plan_max_criteria=max_criteria,
            plan_padding_factor=padding_factor,
        )
        self.comments.append(comment("brief-1", brief(criteria, pad), author="grok-login", created_at=self.now[0]))
        assert self.say("1", GO.format(state="planning"), "grok-login") == "queued-plan"

    def plan(self, comment_id: str, fields: str, body: str, plan_round: int = 1) -> str:
        self.finish_with(comment_id)
        return self.say(comment_id, plan_header(fields, plan_round) + body, "claude-login")

    def claim(self, action: str) -> Job:
        job = self.queue.claim("claude")
        assert job is not None and job.request.action == action
        return job

    def restart_and_replay(self, comment_id: str) -> str:
        old = self.dispatcher
        self.dispatcher = Dispatcher(
            self.queue.path,
            self.queue,
            trusted_logins=old.trusted_logins,
            review_actions=old.review_actions,
            grok_delivery=old.grok_delivery,
            approvals=old.approvals,
        )
        with self.queue.connect() as connection:
            connection.execute("DELETE FROM handled_comments WHERE comment_id = ?", (comment_id,))
        self.now[0] += 10
        self.dispatcher.process(self.snapshot())
        return handled_outcome(self.queue, comment_id)


def yaml_plan(plan: str) -> dict:
    project, findings = parse_factory_context(FACTORY_MD.replace("---\n", f"---\nplan:\n{plan}", 1))
    assert project is not None, findings
    return {"padding_factor": project.config.plan_padding_factor, "max_lines": project.config.plan_max_lines}


CUSTOM = yaml_plan("  padding_factor: 1.25\n  max_lines: 100\n")
NEAR = yaml_plan("  padding_factor: 1.250001\n  max_lines: 100\n")


def size_wakes(flow: SizeFlow) -> list[dict]:
    return [json.loads(row["detail"]) for row in grok_wakes(flow, "clarify") if row["source_comment_id"] == "500"]


@pytest.mark.parametrize(
    ("estimate", "factor", "padded"),
    [(250, 1.6, 400), (251, 1.6, 402), (0, 1.6, 0), (80, 1.25, 100), (81, 1.25, 102), (10, 1.1, 11)],
)
def test_the_estimate_is_padded_exactly_and_rounded_up(estimate: int, factor: float, padded: int) -> None:
    assert padded_estimate(estimate, factor) == padded


@pytest.mark.parametrize(
    ("estimate", "deletions", "effective"),
    [
        (1000, None, 1000),
        (1000, 0, 1000),
        (1000, -3, 1000),
        (100, 101, 100),
        (1000, 900, 190),
        (1000, 1000, 100),
        (5, 5, 1),
        (11, 1, 11),
        (0, 0, 0),
    ],
)
def test_deletions_count_a_tenth_rounded_up(estimate: int, deletions: int | None, effective: int) -> None:
    assert effective_estimate(estimate, deletions) == effective


@pytest.mark.parametrize(
    ("settings", "estimate", "outcome", "padding", "stop"),
    [
        ({}, 250, "queued-plan-build", "", ""),
        ({}, 251, "waiting-max-size", "estimate=251 x1.6=402 (line 400)", "padded 402 over line 400"),
        (CUSTOM, 80, "queued-plan-build", "", ""),
        (CUSTOM, 81, "waiting-max-size", "estimate=81 x1.25=102 (line 100)", "padded 102 over line 100"),
        (NEAR, 80, "waiting-max-size", "estimate=80 x1.250001=101 (line 100)", "padded 101 over line 100"),
    ],
)
def test_the_line_sits_between_the_padded_estimates(
    tmp_path: Path, settings: dict, estimate: int, outcome: str, padding: str, stop: str
) -> None:
    flow = SizeFlow(tmp_path, **settings)

    assert flow.plan("500", "ac=met", estimated(estimate)) == outcome

    if outcome == "queued-plan-build":
        assert flow.state()["workflow_state"] == "building"
        assert json.loads(flow.claim("build").request.detail)["plan_text"] == estimated(estimate).strip()
        assert size_wakes(flow) == []
        return
    state = flow.state()
    assert state["workflow_state"] == "waiting-max"
    assert (state["paused_action"], state["paused_question_id"]) == ("build", "500")
    assert job_count(flow.queue, "build") == 0
    [wake] = size_wakes(flow)
    assert wake["detail"] == (
        f"plan-over-size: {padding}, criteria=2 (line 5), {PR}500\n"
        f"breakdown: unavailable (none given)\nstop: {stop}\n{SPLIT.strip()}"
    )


@pytest.mark.parametrize(("criteria", "outcome"), [(5, "queued-plan-build"), (6, "waiting-max-size")])
def test_more_than_five_criteria_waits_at_any_size(tmp_path: Path, criteria: int, outcome: str) -> None:
    flow = SizeFlow(tmp_path, criteria=criteria)

    assert flow.plan("500", "ac=met", estimated(10)) == outcome
    assert job_count(flow.queue, "build") == (outcome == "queued-plan-build")


def test_criteria_cut_from_a_long_brief_still_count(tmp_path: Path) -> None:
    flow = SizeFlow(tmp_path, criteria=6, pad=" " + "x" * (TEXT_LIMIT // 5))

    assert flow.plan("500", "ac=met", estimated(40)) == "waiting-max-size"
    assert job_count(flow.queue, "build") == 0
    [wake] = size_wakes(flow)
    assert "criteria=6 (line 5)" in wake["detail"]


def test_the_project_sets_its_own_line(tmp_path: Path) -> None:
    flow = SizeFlow(tmp_path, max_lines=50, max_criteria=1)

    assert flow.plan("500", "ac=met", estimated(40, "Plan.\n")) == "waiting-max-size"
    [wake] = size_wakes(flow)
    assert wake["detail"] == (
        f"plan-over-size: estimate=40 x1.6=64 (line 50), criteria=2 (line 1), {PR}500\n"
        "breakdown: unavailable (none given)\nstop: padded 64 over line 50; criteria 2 over line 1\n"
        "no split proposed"
    )


@pytest.mark.parametrize(
    ("author", "body"),
    [("grok-login", ANSWERS), (MAX, GO.format(state="building")), (MAX, "/go\nBuild it as one PR.")],
    ids=["answers", "approver-go", "slash-go"],
)
def test_answers_or_an_approver_go_build_with_the_plan(tmp_path: Path, author: str, body: str) -> None:
    flow = SizeFlow(tmp_path)
    assert flow.plan("500", "ac=met", estimated(760)) == "waiting-max-size"

    assert flow.say("501", body, author) == "resumed-build"

    assert flow.state()["workflow_state"] == "building"
    build = flow.claim("build")
    assert json.loads(build.request.detail)["plan_text"] == estimated(760).strip()
    task = render_brief(build, bot="claude-bot", factory_root=FACTORY_ROOT, context=None)
    assert "## Proposed split" in task.split("## Plan\n", 1)[1]


@pytest.mark.parametrize(
    ("author", "body"), [("grok-login", ANSWERS), (MAX, "/go\nBuild it.")], ids=["answers", "slash-go"]
)
def test_an_edit_after_the_size_wait_does_not_change_the_plan_that_builds(
    tmp_path: Path, author: str, body: str
) -> None:
    flow = SizeFlow(tmp_path)
    assert flow.plan("500", "ac=met", estimated(760)) == "waiting-max-size"
    flow.comments[-1] = replace(
        flow.comments[-1],
        body=plan_header("ac=met") + estimated(760, "REPLACEMENT plan not present in the size wake."),
        edited_at=flow.now[0] + 1,
    )

    assert flow.say("501", body, author) == "resumed-build"

    assert json.loads(flow.claim("build").request.detail)["plan_text"] == estimated(760).strip()
    assert flow.state()["paused_plan_text"] is None


@pytest.mark.parametrize(
    ("estimate", "outcome"),
    [("9" * 4301, "queued-plan-gap"), ("999999999", "waiting-max-size")],
    ids=["past-nine-digits", "nine-digits"],
)
def test_an_estimate_past_nine_digits_is_no_estimate_and_nine_digits_park(
    tmp_path: Path, estimate: str, outcome: str
) -> None:
    flow = SizeFlow(tmp_path)

    assert flow.plan("500", "ac=met", f"Estimate: {estimate}\n\n{PLAN_BODY}") == outcome

    assert job_count(flow.queue, "build") == 0
    if outcome == "queued-plan-gap":
        assert json.loads(flow.claim("plan").request.detail)["unmapped"] == "expected size"


@pytest.mark.parametrize("estimate", ["1,000", "1 000", "1.000", "1k"])
def test_a_malformed_estimate_never_builds_on_its_prefix(tmp_path: Path, estimate: str) -> None:
    flow = SizeFlow(tmp_path)

    assert flow.plan("500", "ac=met", f"Estimate: {estimate}\n\n{PLAN_BODY}") == "queued-plan-gap"

    assert job_count(flow.queue, "build") == 0
    assert json.loads(flow.claim("plan").request.detail)["unmapped"] == "expected size"


def test_a_go_from_a_bot_leaves_the_size_wait(tmp_path: Path) -> None:
    flow = SizeFlow(tmp_path)
    assert flow.plan("500", "ac=met", estimated(760)) == "waiting-max-size"

    assert flow.say("501", GO.format(state="building"), APP_BOT) == "go-not-from-approver"

    assert flow.state()["workflow_state"] == "waiting-max"
    assert job_count(flow.queue, "build") == 0


def test_a_replayed_over_size_plan_queues_nothing_new(tmp_path: Path) -> None:
    flow = SizeFlow(tmp_path)
    assert flow.plan("500", "ac=met", estimated(760)) == "waiting-max-size"
    with flow.queue.connect() as connection:
        connection.execute("DELETE FROM handled_comments WHERE comment_id = '500'")
        jobs = connection.execute("SELECT count(*) FROM jobs").fetchone()[0]

    flow.dispatcher.process(flow.snapshot())

    with flow.queue.connect() as connection:
        assert connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == jobs
    assert flow.state()["workflow_state"] == "waiting-max"
    assert len(size_wakes(flow)) == 1


FIXTURE_HEAVY = f"Estimate: 760\nBreakdown: production=60 tests=80 fixtures=600 docs=20\n\n{PLAN_BODY}"
SLASH_GO = "/go\nBuild it as one PR."
STALE = "size-approval-stale"


def parked(tmp_path: Path) -> SizeFlow:
    flow = SizeFlow(tmp_path)
    assert flow.plan("500", "ac=met", FIXTURE_HEAVY) == "waiting-max-size"
    return flow


def set_plan(flow: SizeFlow, **limits: object) -> None:
    flow.factory = replace(flow.factory, **limits)


def change_criterion(flow: SizeFlow) -> None:
    flow.comments[0] = replace(flow.comments[0], body=flow.comments[0].body.replace("Criterion 2.", "Another check."))


def test_an_unapproved_over_size_plan_stops_and_binds_its_inputs(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    flow.dispatcher.process(flow.snapshot())

    assert flow.state()["workflow_state"] == "waiting-max"
    assert job_count(flow.queue, "build") == 0
    [wake] = size_wakes(flow)
    assert wake["size_inputs"] == {
        "repo": "owner/repo",
        "ticket_id": "42",
        "head": HEADS[0],
        "plan_comment_id": "500",
        "plan_sha256": hashlib.sha256(FIXTURE_HEAVY.strip().encode()).hexdigest(),
        "estimate": 760,
        "deletions": None,
        "breakdown": "production=60 tests=80 fixtures=600 docs=20 (sums to estimate 760)",
        "plan_max_lines": 400,
        "plan_max_criteria": 5,
        "plan_padding_factor": 1.6,
        "criteria": 2,
        "criteria_sha256": hashlib.sha256(b'["Criterion 1.","Criterion 2."]').hexdigest(),
    }


@pytest.mark.parametrize("body", [SLASH_GO, GO.format(state="building")], ids=["slash-go", "go"])
def test_one_approval_of_a_fixture_heavy_plan_builds_once_across_redelivery_and_restart(
    tmp_path: Path, body: str
) -> None:
    flow = parked(tmp_path)

    assert flow.say("501", body, MAX) == "resumed-build"
    flow.dispatcher.process(flow.snapshot())
    assert handled_outcome(flow.queue, "501") == "resumed-build"
    for _ in range(2):
        assert flow.restart_and_replay("501") == "resumed-build"

    assert flow.state()["workflow_state"] == "building"
    assert job_count(flow.queue, "build") == 1
    assert len(size_wakes(flow)) == 1
    assert json.loads(flow.claim("build").request.detail)["plan_text"] == FIXTURE_HEAVY.strip()


APPROVALS = pytest.mark.parametrize(
    ("author", "body"),
    [(MAX, SLASH_GO), (MAX, GO.format(state="building")), ("grok-login", ANSWERS)],
    ids=["slash-go", "go", "answers"],
)


@APPROVALS
@pytest.mark.parametrize(
    ("drift", "changed", "stop"),
    [
        (lambda flow: setattr(flow, "head", HEADS[1]), f"head {HEADS[0]} -> {HEADS[1]}", "padded 1216 over line 400"),
        (lambda flow: set_plan(flow, plan_max_lines=200), "plan_max_lines 400 -> 200", "padded 1216 over line 200"),
    ],
    ids=["head", "lines"],
)
def test_drift_after_the_stop_and_before_the_answer_needs_fresh_review(
    tmp_path: Path, drift, changed: str, stop: str, author: str, body: str
) -> None:
    flow = parked(tmp_path)
    drift(flow)

    assert flow.say("501", body, author) == STALE

    flow.dispatcher.process(flow.snapshot())
    assert flow.restart_and_replay("501") == STALE
    assert flow.state()["workflow_state"] == "waiting-max"
    assert job_count(flow.queue, "build") == 0
    _, wake = size_wakes(flow)
    lines = wake["detail"].splitlines()
    assert lines[0].startswith("plan-over-size: estimate=760 x1.6=1216 (line ")
    assert f"stop: {stop}; approval needs fresh review" in lines
    assert f"changed: {changed}" in lines

    assert flow.say("502", body, author) == "resumed-build"
    assert flow.restart_and_replay("501") == STALE
    assert flow.restart_and_replay("502") == "resumed-build"
    assert job_count(flow.queue, "build") == 1
    assert len(size_wakes(flow)) == 2


@pytest.mark.parametrize(
    ("drift", "changed"),
    [
        (lambda flow: set_plan(flow, plan_max_criteria=4), "plan_max_criteria 5 -> 4"),
        (lambda flow: set_plan(flow, plan_padding_factor=1.5), "plan_padding_factor 1.6 -> 1.5"),
        (lambda flow: set_plan(flow, plan_max_lines=5000), "plan_max_lines 400 -> 5000"),
        (change_criterion, "criteria text"),
        (lambda flow: flow.comments.pop(), "plan_comment_id 500 -> None"),
    ],
    ids=["criteria-line", "padding", "loosened-line", "criterion-text", "plan-comment-gone"],
)
def test_any_other_changed_input_needs_fresh_review(tmp_path: Path, drift, changed: str) -> None:
    flow = parked(tmp_path)
    drift(flow)

    assert flow.say("501", SLASH_GO, MAX) == STALE

    assert job_count(flow.queue, "build") == 0
    assert f"changed: {changed}" in size_wakes(flow)[-1]["detail"].splitlines()
    assert flow.say("502", SLASH_GO, MAX) == "resumed-build"
    assert job_count(flow.queue, "build") == 1


def test_an_input_that_changes_back_does_not_revive_a_stale_approval(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    flow.head = HEADS[1]
    assert flow.say("501", SLASH_GO, MAX) == STALE
    flow.head = HEADS[0]

    assert flow.restart_and_replay("501") == STALE

    assert job_count(flow.queue, "build") == 0


def test_a_second_approval_posted_before_the_refreshed_stop_does_not_approve_it(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    flow.head = HEADS[1]
    posted = flow.now[0] + 1
    for comment_id in ("501", "502"):
        flow.comments.append(comment(comment_id, SLASH_GO, author=MAX, created_at=posted, url=f"{PR}{comment_id}"))
    flow.now[0] += 10

    flow.dispatcher.process(flow.snapshot())

    assert [handled_outcome(flow.queue, comment_id) for comment_id in ("501", "502")] == [STALE, STALE]
    assert job_count(flow.queue, "build") == 0


def post(flow: SizeFlow, comment_id: str, body: str, author: str, at: float) -> None:
    flow.comments.append(comment(comment_id, body, author=author, created_at=at, url=f"{PR}{comment_id}"))


def test_two_approvals_in_the_second_of_the_refreshed_stop_do_not_approve_it(tmp_path: Path) -> None:
    flow = parked(tmp_path)
    flow.head = HEADS[1]
    second = flow.now[0] + 10
    post(flow, "501", SLASH_GO, MAX, second)
    post(flow, "502", SLASH_GO, MAX, second)
    flow.now[0] = second + 0.5

    flow.dispatcher.process(flow.snapshot())

    assert [handled_outcome(flow.queue, comment_id) for comment_id in ("501", "502")] == [STALE, STALE]
    assert job_count(flow.queue, "build") == 0

    post(flow, "503", SLASH_GO, MAX, second + 1)
    flow.now[0] = second + 1.5
    flow.dispatcher.process(flow.snapshot())
    assert handled_outcome(flow.queue, "503") == "resumed-build"
    assert job_count(flow.queue, "build") == 1


@pytest.mark.parametrize("ahead", [0, 5], ids=["same-second", "github-clock-ahead"])
def test_a_go_handled_before_the_stop_does_not_approve_it_when_replayed(tmp_path: Path, ahead: int) -> None:
    flow = SizeFlow(tmp_path)
    second = flow.now[0] + 10
    post(flow, "499", SLASH_GO, MAX, second + ahead)
    flow.now[0] = second + 0.2
    flow.dispatcher.process(flow.snapshot())
    assert handled_outcome(flow.queue, "499") == "slash-go-no-target"
    flow.finish_with("500")
    post(flow, "500", plan_header("ac=met") + FIXTURE_HEAVY, "claude-login", second + ahead)
    flow.now[0] = second + 0.8
    flow.dispatcher.process(flow.snapshot())
    assert handled_outcome(flow.queue, "500") == "waiting-max-size"

    assert flow.restart_and_replay("499") == STALE

    assert flow.state()["workflow_state"] == "waiting-max"
    assert job_count(flow.queue, "build") == 0


class IssueFlow(SizeFlow):
    """SizeFlow whose criteria come from a source issue that is read again at the answer."""

    body: str | None = "## Acceptance criteria\n- Criterion 1.\n- Criterion 2.\n"
    cached: str | None = body

    def read(self) -> str | None:
        return self.body

    def snapshot(self) -> TrackedTicket:
        return replace(super().snapshot(), issue_body=self.cached, read_issue_body=self.read)


@APPROVALS
@pytest.mark.parametrize("cached", [IssueFlow.cached, None], ids=["cached", "never-read"])
def test_an_unread_source_issue_builds_nothing_and_the_approval_is_retried(
    tmp_path: Path, author: str, body: str, cached: str | None
) -> None:
    flow = IssueFlow(tmp_path)
    assert flow.plan("500", "ac=met", FIXTURE_HEAVY) == "waiting-max-size"
    readable, flow.body, flow.cached = flow.body, None, cached

    with pytest.raises(RetryableStateError, match="could not read source issue body for owner/repo#42"):
        flow.say("501", body, author)

    assert flow.state()["workflow_state"] == "waiting-max"
    assert job_count(flow.queue, "build") == 0
    assert len(size_wakes(flow)) == 1

    flow.body = readable
    flow.dispatcher.process(flow.snapshot())
    assert handled_outcome(flow.queue, "501") == "resumed-build"
    assert job_count(flow.queue, "build") == 1


def test_an_edited_source_issue_needs_fresh_review_once_it_can_be_read(tmp_path: Path) -> None:
    flow = IssueFlow(tmp_path)
    assert flow.plan("500", "ac=met", FIXTURE_HEAVY) == "waiting-max-size"
    flow.body = None
    with pytest.raises(RetryableStateError):
        flow.say("501", SLASH_GO, MAX)
    flow.body = "## Acceptance criteria\n- Criterion 1.\n- Another check.\n"

    flow.dispatcher.process(flow.snapshot())

    assert handled_outcome(flow.queue, "501") == STALE
    assert job_count(flow.queue, "build") == 0
    assert "changed: criteria text" in size_wakes(flow)[-1]["detail"].splitlines()


@pytest.mark.parametrize("after", [0.5, 10.0], ids=["same-second", "later"])
def test_one_approval_handled_twice_at_once_is_refused_once(tmp_path: Path, after: float) -> None:
    flow = IssueFlow(tmp_path)
    assert flow.plan("500", "ac=met", FIXTURE_HEAVY) == "waiting-max-size"
    flow.head = HEADS[1]
    second = flow.now[0] + 10
    post(flow, "501", SLASH_GO, MAX, second)
    flow.now[0] = second + after
    both_read = threading.Barrier(2, timeout=30)

    def read() -> str | None:
        both_read.wait()
        return flow.body

    snapshot = replace(flow.snapshot(), read_issue_body=read)
    with ThreadPoolExecutor(2) as pool:
        runs = [pool.submit(flow.dispatcher._resume_paused, snapshot, snapshot.comments[-1]) for _ in range(2)]
        outcomes = [run.result() for run in runs]

    assert outcomes == [(True, STALE)] * 2
    assert flow.state()["workflow_state"] == "waiting-max"
    assert job_count(flow.queue, "build") == 0
    assert len(size_wakes(flow)) == 2


@pytest.mark.parametrize("author", [APP_BOT, "max-login"])
def test_an_unrelated_approver_does_not_approve_a_size_stop(tmp_path: Path, author: str) -> None:
    flow = parked(tmp_path)

    assert flow.say("501", SLASH_GO, author) == "go-not-from-approver"

    assert flow.state()["workflow_state"] == "waiting-max"
    assert job_count(flow.queue, "build") == 0


@pytest.mark.parametrize("record", [None, "400", {}], ids=["missing", "malformed", "empty"])
def test_a_stop_without_a_usable_record_needs_fresh_review(tmp_path: Path, record: object) -> None:
    flow = parked(tmp_path)
    [wake] = size_wakes(flow)
    del wake["size_inputs"]
    with flow.queue.connect() as connection:
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE action = 'clarify' AND source_comment_id = '500'",
            (json.dumps(wake if record is None else wake | {"size_inputs": record}),),
        )

    assert flow.say("501", SLASH_GO, MAX) == STALE

    assert job_count(flow.queue, "build") == 0
    assert "changed: no usable record of the approved inputs" in size_wakes(flow)[-1]["detail"].splitlines()
    assert flow.say("502", SLASH_GO, MAX) == "resumed-build"


def test_a_go_from_before_a_new_plan_does_not_approve_it(tmp_path: Path) -> None:
    flow = SizeFlow(tmp_path)
    assert flow.plan("500", "ac=unmet unsat=ac-2", FIXTURE_HEAVY) == "queued-plan-gap"
    assert flow.say("501", SLASH_GO, MAX) == "slash-go-no-target"
    assert flow.plan("600", "ac=met", FIXTURE_HEAVY, 2) == "waiting-max-size"

    assert flow.restart_and_replay("501") == STALE

    assert flow.state()["workflow_state"] == "waiting-max"
    assert job_count(flow.queue, "build") == 0


def test_a_plan_without_an_estimate_is_a_plan_with_a_gap(tmp_path: Path) -> None:
    flow = SizeFlow(tmp_path)

    assert flow.plan("500", "ac=met", PLAN_BODY) == "queued-plan-gap"

    second = flow.claim("plan")
    detail = json.loads(second.request.detail)
    assert (detail["plan_round"], detail["unmapped"], detail["plan_text"]) == (2, "expected size", PLAN_BODY.strip())
    flow.queue.finish(second.id, owner="claude", handoff_comment_id="600")
    assert flow.say("600", plan_header("ac=met", 2) + "Plan.\n", "claude-login") == "stuck-plan-gaps"
    assert job_count(flow.queue, "build") == 0


def test_a_round_2_plan_brief_names_the_unmapped_criterion_and_quotes_the_first_plan(tmp_path: Path) -> None:
    flow = SizeFlow(tmp_path)

    assert flow.plan("500", "ac=unmet unsat=ac-2", estimated(120)) == "queued-plan-gap"

    task = render_brief(flow.claim("plan"), bot="claude-bot", factory_root=FACTORY_ROOT, context=None)
    assert "The first plan left `ac-2` unmapped." in task
    assert "- ac-1: the brief. Proof: a snapshot." in task.split("## First plan\n", 1)[1]


def test_the_split_section_ends_at_the_next_heading_of_its_level() -> None:
    assert proposed_split(PLAN_BODY) == SPLIT.strip()
    assert proposed_split("### Proposed split\nA.\n#### Detail\nB.\n## Next\nC.") == (
        "### Proposed split\nA.\n#### Detail\nB."
    )
    assert proposed_split("Plan.") == "no split proposed"
    cut = proposed_split("## Proposed split\n" + "x" * 5000)
    assert len(cut) < 4100 and cut.endswith("read the rest in the plan]")


PARTS = (
    "## Proposed split\n\n"
    "### Brief half\n- ac-1: the brief renders the parts.\n\nEstimate: 140\n\n"
    "### Dispatch half\n- ac-2: the dispatcher files the parts.\n\nEstimate: 160\n"
)
SPLIT_BODY = f"## Plan\n- ac-1: the brief.\n- ac-2: the dispatcher.\n\n{PARTS}\n## Out of scope\nNothing.\n"


class FlakyCreates(FollowupActions):
    def __init__(self, fail_at: int = 0) -> None:
        super().__init__()
        self.fail_at = fail_at
        self.pr_closed = False
        self.close_error: Exception | None = None
        self.close_merged = False

    def file_issue(self, *args) -> int:
        if self.fail_at and self.creates + 1 == self.fail_at:
            self.fail_at = 0
            raise RuntimeError("transient GitHub failure")
        return super().file_issue(*args)

    def close_pull(self, ticket: TrackedTicket) -> None:
        if self.close_error is not None:
            error, self.close_error = self.close_error, None
            raise error
        if self.close_merged:
            raise AlreadyMergedShip(f"PR #{ticket.ticket_id} is merged")
        if not self.pr_closed:
            super().close_pull(ticket)
        self.pr_closed = True


class SplitFlow(SizeFlow):
    def __init__(
        self, tmp_path: Path, *, fail_at: int = 0, tickets: str = "github", intake_label: str | None = "factory:ready"
    ):
        self.intake_label = intake_label
        self.closed = False
        super().__init__(tmp_path)
        self.actions = FlakyCreates(fail_at)
        self.dispatcher.review_actions = self.actions
        self.factory = replace(self.factory, tickets=tickets)

    def snapshot(self) -> TrackedTicket:
        return replace(super().snapshot(), intake_label=self.intake_label, source_issue="#1117", closed=self.closed)

    def poll(self) -> None:
        self.now[0] += 10
        self.dispatcher.process(self.snapshot())

    def links(self) -> list[str]:
        return [text for text in self.actions.pr_comments if has_marker(text, split_link_marker("500"))]

    def transitions(self, to_state: str) -> list[tuple[str, str]]:
        with self.queue.connect() as connection:
            rows = connection.execute(
                "SELECT from_state, source FROM ticket_transitions WHERE ticket_id = '42' AND to_state = ?",
                (to_state,),
            ).fetchall()
        return [(row["from_state"], row["source"]) for row in rows]


def test_an_over_size_parsed_split_files_its_parts_and_abandons(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path)

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"

    assert list(flow.actions.issues) == [300, 301]
    (first_title, first, first_labels), (second_title, second, second_labels) = flow.actions.issues.values()
    assert (first_title, second_title) == ("Brief half", "Dispatch half")
    assert first_labels == second_labels == ("factory:ready",)
    for body in (first, second):
        assert body.startswith(f"Split from #1117 (plan {PR}500).\n")
        assert "Risk: high\nPlan first: no\n" in body
    assert "Depends on: none" in first and "- ac-1: the brief renders the parts." in first
    assert "Depends on: #300" in second and "Estimate: 160" in second
    [link] = flow.links()
    assert "#300" in link and "#301" in link
    state = flow.state()
    assert (state["workflow_state"], state["paused_plan_text"], state["plan_check_comment_id"]) == (
        "abandoned", None, None
    )
    assert flow.transitions("abandoned") == [("plan-check", "plan-auto-split")]
    assert job_count(flow.queue, "build") == 0
    assert size_wakes(flow) == []
    assert flow.actions.pulls_closed == ["42"]

    flow.closed = True
    flow.poll()

    assert flow.transitions("abandoned") == [("plan-check", "plan-auto-split")]
    assert size_wakes(flow) == []


def test_a_failed_filing_leaves_the_ticket_at_plan_check_and_the_next_poll_finishes(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path, fail_at=2)

    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"

    assert list(flow.actions.issues) == [300]
    assert flow.links() == []
    assert flow.state()["workflow_state"] == "plan-check"
    assert any(ref.ticket_id == "42" for ref in flow.dispatcher._tracked_refs(flow.now[0]))

    flow.poll()

    assert list(flow.actions.issues) == [300, 301]
    assert len(flow.links()) == 1
    assert flow.state()["workflow_state"] == "abandoned"


def test_a_crash_after_the_link_comment_abandons_without_writing_again(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path)
    flow.actions.crash_after_post = True

    with pytest.raises(SystemExit):
        flow.plan("500", "ac=met", estimated(300, SPLIT_BODY))
    assert flow.state()["workflow_state"] == "plan-check"
    flow.actions.crash_after_post = False
    flow.poll()

    assert flow.actions.creates == 2
    assert len(flow.links()) == 1
    assert flow.transitions("abandoned") == [("plan-check", "plan-auto-split")]


def test_a_replayed_auto_split_plan_never_builds(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path, fail_at=1)
    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"
    with flow.queue.connect() as connection:
        connection.execute("DELETE FROM handled_comments WHERE comment_id = '500'")

    flow.poll()

    assert handled_outcome(flow.queue, "500") == "auto-split"
    assert flow.transitions("building") == []
    assert list(flow.actions.issues) == [300, 301]
    assert flow.state()["workflow_state"] == "abandoned"
    assert job_count(flow.queue, "build") == 0


def test_an_edit_after_the_split_decision_does_not_change_the_parts(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path, fail_at=1)
    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"
    flow.comments[-1] = replace(
        flow.comments[-1],
        body=plan_header("ac=met") + estimated(300, SPLIT_BODY.replace("Brief half", "REPLACEMENT")),
        edited_at=flow.now[0] + 1,
    )

    flow.poll()

    assert [title for title, _, _ in flow.actions.issues.values()] == ["Brief half", "Dispatch half"]


def test_max_closing_the_pr_mid_split_stops_the_drain(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path, fail_at=2)
    assert flow.plan("500", "ac=met", estimated(300, SPLIT_BODY)) == "auto-split"

    flow.closed = True
    flow.poll()
    flow.closed = False
    flow.poll()

    assert list(flow.actions.issues) == [300]
    assert flow.links() == []
    assert flow.transitions("abandoned") == [("plan-check", "closed-unmerged")]


@pytest.mark.parametrize(
    ("estimate", "outcome", "filed"),
    [(249, "queued-plan-build", []), (250, "queued-plan-build", []), (251, "auto-split", [300, 301])],
)
def test_a_parsed_split_auto_files_only_over_the_line(
    tmp_path: Path, estimate: int, outcome: str, filed: list[int]
) -> None:
    flow = SplitFlow(tmp_path)

    assert flow.plan("500", "ac=met", estimated(estimate, SPLIT_BODY)) == outcome

    assert list(flow.actions.issues) == filed


@pytest.mark.parametrize(
    ("body", "tickets", "intake_label"),
    [
        (PLAN_BODY, "github", "factory:ready"),
        (SPLIT_BODY.split("### Dispatch half")[0], "github", "factory:ready"),
        (SPLIT_BODY, "linear", "factory:ready"),
        (SPLIT_BODY, "github", None),
    ],
    ids=["numbered-list", "one-part", "linear", "no-intake-label"],
)
def test_a_split_that_does_not_parse_or_a_linear_or_unlabelled_repo_still_parks(
    tmp_path: Path, body: str, tickets: str, intake_label: str | None
) -> None:
    flow = SplitFlow(tmp_path, tickets=tickets, intake_label=intake_label)

    assert flow.plan("500", "ac=met", estimated(251, body)) == "waiting-max-size"

    assert flow.actions.issues == {}
    assert flow.state()["workflow_state"] == "waiting-max"
    assert len(size_wakes(flow)) == 1


def test_bootstrap_plan_brief_uses_preset() -> None:
    context, findings = parse_factory_context(FACTORY_MD.replace("---\n", "---\nmode: bootstrap\n", 1))
    assert context is not None, findings
    text = render_brief(brief_job("plan"), bot="claude-bot", factory_root=FACTORY_ROOT, context=context)
    assert "multiplies the estimate by 1.2 and rounds up. Above 900 lines or 8 criteria" in text


def brief_depends_line(*parts: int) -> str:
    text = render_brief(brief_job("plan"), bot="claude-bot", factory_root=FACTORY_ROOT, context=None)
    size = next(line for line in text.splitlines() if line.startswith("4. The size check "))
    template = next(code for code in re.findall(r"`([^`]*)`", size) if code.startswith("Depends on: part"))
    refs = iter(str(part) for part in parts)
    return re.sub(r"<[^>]+>", lambda _: next(refs, str(parts[-1])), template)


def test_a_part_written_to_the_brief_keeps_every_prerequisite_when_filed(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path)
    parts = (
        "## Proposed split\n"
        "### One\n- ac-1: one.\nEstimate: 100\nDepends on: none\n"
        "### Two\n- ac-2: two.\nEstimate: 100\nDepends on: none\n"
        f"### Three\n- ac-3: three.\nEstimate: 100\n{brief_depends_line(1, 2)}\n"
    )

    assert flow.plan("500", "ac=met", estimated(300, f"## Plan\n- ac-1: a.\n\n{parts}")) == "auto-split"

    assert list(flow.actions.issues) == [300, 301, 302]
    assert "Depends on: #300, #301\n" in flow.actions.issues[302][1]


WRAPPED_PARTS = (
    "## Proposed split\n"
    "### Parser\n- ac-1: The parser returns values.\n  Invalid inputs must return HTTP 400.\nEstimate: 100\nDepends on: none\n"
    "### Integration\n- ac-2: The app uses the parser.\nEstimate: 100\n"
)


def test_a_split_files_each_wrapped_criterion_whole(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path)

    assert flow.plan("500", "ac=met", estimated(600, WRAPPED_PARTS)) == "auto-split"

    assert flow.state()["workflow_state"] == "abandoned"
    (_, first, _), (_, second, _) = flow.actions.issues.values()
    assert "- ac-1: The parser returns values. Invalid inputs must return HTTP 400.\n" in first
    assert "Estimate: 100" in first and "Depends on: none" in first
    assert "Depends on: #300" in second


INTAKE_HEAD = "Risk: high\nPlan first: no\nDepends on: none\n\n## Acceptance criteria\n"
FIELD_CONTINUATION = (
    "- ac-1: The summary renders these literal lines.\n"
    "  Estimate: unavailable when the input is missing.\n"
    "  Invalid inputs must return HTTP 400.\n"
)
WRAPPED = "- ac-1: The parser returns values.\n  Invalid inputs must return HTTP 400.\n"
SECOND = "- ac-2: Use the summary.\n"


@pytest.mark.parametrize("criterion", [WRAPPED, FIELD_CONTINUATION], ids=["wrapped", "field-continuation"])
def test_each_child_carries_the_criteria_intake_reads_from_the_plan(tmp_path: Path, criterion: str) -> None:
    plan = (
        "## Proposed split\n### Summary\n" + criterion + "Estimate: 100\nDepends on: none\n"
        "### Integration\n" + SECOND + "Estimate: 100\n"
    )
    flow = SplitFlow(tmp_path)

    assert flow.plan("500", "ac=met", estimated(600, plan)) == "auto-split"

    assert flow.state()["workflow_state"] == "abandoned"
    children = [parse_intake(body, labels) for _, body, labels in flow.actions.issues.values()]
    parents = [parse_intake(INTAKE_HEAD + text, ("factory:ready",)) for text in (criterion, SECOND)]
    assert [child.defects for child in children] == [(), ()]
    assert [child.criteria for child in children] == [parent.criteria for parent in parents]
    assert "Estimate: 100" in flow.actions.issues[300][1]


def test_a_split_whose_child_intake_would_drop_a_criterion_parks_instead(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = (
        "## Proposed split\n### Restart\n- ac-1: The operator restarts the service on the box.\nEstimate: 100\n"
        "### Integration\n" + SECOND + "Estimate: 100\n"
    )
    flow = SplitFlow(tmp_path)

    assert flow.plan("500", "ac=met", estimated(600, plan)) == "waiting-max-size"

    assert flow.actions.issues == {}
    assert flow.state()["workflow_state"] == "waiting-max"
    assert len(size_wakes(flow)) == 1
    assert "auto-split part 1 rejected: no-criteria: " in capsys.readouterr().err


def test_a_split_whose_child_intake_reads_fewer_criteria_says_how_many(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = (
        "## Proposed split\n### Restart\n- ac-1: The operator restarts the service on the box.\n"
        "- ac-2: The service reports healthy.\nEstimate: 100\n### Integration\n" + SECOND + "Estimate: 100\n"
    )
    flow = SplitFlow(tmp_path)

    assert flow.plan("500", "ac=met", estimated(600, plan)) == "waiting-max-size"

    assert flow.actions.issues == {}
    assert "auto-split part 1 rejected: criteria-mismatch: expected 2 criteria, intake read 1" in (
        capsys.readouterr().err
    )


def test_a_split_citing_the_parent_plan_url_auto_files(tmp_path: Path) -> None:
    criterion = f"- ac-1: The brief follows the plan at {PR}500.\n"
    plan = (
        "## Proposed split\n### Brief\n" + criterion + "Estimate: 100\n"
        "### Integration\n" + SECOND + "Estimate: 100\n"
    )
    flow = SplitFlow(tmp_path)

    assert flow.plan("500", "ac=met", estimated(600, plan)) == "auto-split"

    assert list(flow.actions.issues) == [300, 301]
    assert criterion in flow.actions.issues[300][1]


def test_a_split_whose_child_cites_another_pr_parks_and_says_why(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = (
        "## Proposed split\n### Brief\n- ac-1: Lands after https://github.com/owner/app/pull/12 does.\n"
        "Estimate: 100\n### Integration\n" + SECOND + "Estimate: 100\n"
    )
    flow = SplitFlow(tmp_path)

    assert flow.plan("500", "ac=met", estimated(600, plan)) == "waiting-max-size"

    assert flow.actions.issues == {}
    assert "auto-split part 1 rejected: other-prs-criterion: criterion about other PRs" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("deletions", "outcome", "padding"),
    [
        (900, "queued-plan-build", ""),
        (500, "waiting-max-size", "estimate=1000 deletions=500 effective=550 x1.6=880 (line 400)"),
    ],
)
def test_pure_deletions_weigh_a_tenth_against_the_line(
    tmp_path: Path, deletions: int, outcome: str, padding: str
) -> None:
    flow = SizeFlow(tmp_path)

    assert flow.plan("500", "ac=met", f"Estimate: 1000\nDeletions: {deletions}\n\n{PLAN_BODY}") == outcome

    if outcome == "queued-plan-build":
        assert flow.state()["workflow_state"] == "building"
        return
    [wake] = size_wakes(flow)
    assert wake["detail"].startswith(f"plan-over-size: {padding}, criteria=2 (line 5), ")


@pytest.mark.parametrize("deletions", [0, 300])
def test_zero_or_out_of_range_deletions_keep_the_plain_estimate(tmp_path: Path, deletions: int) -> None:
    flow = SizeFlow(tmp_path)

    assert flow.plan("500", "ac=met", f"Estimate: 251\nDeletions: {deletions}\n\n{PLAN_BODY}") == "waiting-max-size"

    [wake] = size_wakes(flow)
    assert wake["detail"].startswith("plan-over-size: estimate=251 x1.6=402 (line 400), criteria=2 (line 5), ")


@pytest.mark.parametrize(
    ("line", "breakdown"),
    [
        (
            "Breakdown: production=120 tests=80 fixtures=700 docs=100",
            Breakdown((("production", 120), ("tests", 80), ("fixtures", 700), ("docs", 100))),
        ),
        ("  Breakdown:  docs=0   tests=1000  ", Breakdown((("tests", 1000), ("docs", 0)))),
        ("Breakdown: fixtures=900", Breakdown((("fixtures", 900),), "inconsistent")),
        ("Breakdown: fixtures=1000\nBreakdown: tests=5", Breakdown((("fixtures", 1000),))),
        ("The breakdown: tests=1000", Breakdown((), "none given")),
    ],
    ids=["all", "subset-any-order", "sum-off", "first-line-wins", "prose"],
)
def test_breakdown_parses_each_category_and_any_subset(line: str, breakdown: Breakdown) -> None:
    body = f"Estimate: 1000\n{line}\n\n{PLAN_BODY}"

    assert plan_breakdown(body) == breakdown
    assert plan_estimate(body) == 1000


DECLARED = "Estimate: 600\nBreakdown: production=500 tests=100\n"
EXAMPLE = "Breakdown: tests=600"


@pytest.mark.parametrize(
    "body",
    [
        f"```\n{EXAMPLE}\n```\n\n{DECLARED}",
        f"~~~text\nEstimate: 600\n{EXAMPLE}\n~~~\n\n{DECLARED}",
        f"Estimate: 600\n```\n{EXAMPLE}\n```\nBreakdown: production=500 tests=100\n",
        f"For example:\n\n    Estimate: 600\n    {EXAMPLE}\n\n{DECLARED}",
        f"For example:\n{EXAMPLE}\n\n{DECLARED}",
        "Estimate: 600\nDeletions: 50\n\nBreakdown: production=500 tests=100\n",
    ],
    ids=["fence-before", "fenced-pair-before", "fence-between", "indented-before", "prose-before", "after-deletions"],
)
def test_the_wake_reports_the_breakdown_of_the_parent_estimate(tmp_path: Path, body: str) -> None:
    flow = SizeFlow(tmp_path)

    assert flow.plan("500", "ac=met", f"{body}\n{PLAN_BODY}") == "waiting-max-size"

    [wake] = size_wakes(flow)
    assert "\nbreakdown: production=500 tests=100 (sums to estimate 600)\n" in wake["detail"]


@pytest.mark.parametrize(
    "body",
    [
        f"Estimate: 600\n\n## Proposed split\n### Half\n- ac-1: a.\n\nEstimate: 600\n{EXAMPLE}\n",
        f"## Proposed split\n### Half\n- ac-1: a.\n\nEstimate: 600\n{EXAMPLE}\n",
        f"Estimate: 600\n\n```\n{EXAMPLE}\n```\n",
        f"Estimate: 600\n\nThe next line shows the format.\n{EXAMPLE}\n",
        f"{EXAMPLE}\n",
    ],
    ids=["split-part", "only-a-split-part-is-sized", "fence-after", "prose-after", "no-estimate"],
)
def test_an_example_or_a_split_part_is_not_the_parent_breakdown(body: str) -> None:
    assert plan_breakdown(body) == Breakdown((), "none given")


@pytest.mark.parametrize("plan_mode", ["full", "light"])
def test_the_plan_brief_asks_for_an_optional_breakdown(plan_mode: str) -> None:
    text = render_brief(
        brief_job("plan", plan_mode=plan_mode), bot="claude-bot", factory_root=FACTORY_ROOT, context=None
    )

    estimate, ask = text[text.index("3. Estimate "):].splitlines()[:2]
    assert "Put `Estimate: <n>`" in estimate and "`orch job done` requires it." in estimate
    assert "Optional" in ask and "`Breakdown: production=<n> tests=<n> fixtures=<n> docs=<n>`" in ask
    assert "never changes the size" in ask


@pytest.mark.parametrize(
    ("criteria", "sizes", "first", "breakdown", "stop"),
    [
        (
            2,
            "Estimate: 251",
            "estimate=251 x1.6=402 (line 400), criteria=2 (line 5)",
            "unavailable (none given)",
            "padded 402 over line 400",
        ),
        (
            2,
            "Estimate: 1000\nDeletions: 500\nBreakdown: production=120 tests=80 fixtures=700 docs=100",
            "estimate=1000 deletions=500 effective=550 x1.6=880 (line 400), criteria=2 (line 5)",
            "production=120 tests=80 fixtures=700 docs=100 (sums to estimate 1000)",
            "padded 880 over line 400",
        ),
        (
            6,
            "Estimate: 10\nBreakdown: production=4 tests=6",
            "estimate=10 x1.6=16 (line 400), criteria=6 (line 5)",
            "production=4 tests=6 (sums to estimate 10)",
            "criteria 6 over line 5",
        ),
    ],
    ids=["plain", "deletions", "criteria-only"],
)
def test_the_size_wake_audits_total_breakdown_credit_padding_line_and_stop(
    tmp_path: Path, criteria: int, sizes: str, first: str, breakdown: str, stop: str
) -> None:
    flow = SizeFlow(tmp_path, criteria=criteria)

    assert flow.plan("500", "ac=met", f"{sizes}\n\n{PLAN_BODY}") == "waiting-max-size"

    [wake] = size_wakes(flow)
    assert wake["detail"] == (
        f"plan-over-size: {first}, {PR}500\nbreakdown: {breakdown}\nstop: {stop}\n{SPLIT.strip()}"
    )
    assert wake["detail"].count("deletions=") == ("Deletions:" in sizes)


@pytest.mark.parametrize(
    ("max_lines", "deletions", "audit"),
    [
        (
            400,
            "Deletions: 50\n",
            [
                f"plan-over-size: estimate=300 deletions=50 effective=255 x1.6=408 (line 400), criteria=2 (line 5), {PR}500",
                "breakdown: production=300 (sums to estimate 300)",
                "stop: padded 408 over line 400; auto-split rejected",
            ],
        ),
        (
            1000,
            "Deletions: 50\n",
            [
                f"plan-over-size: auto-split rejected, {PR}500",
                "size: estimate=300 deletions=50 effective=255 x1.6=408 (line 1000), criteria=2 (line 5)",
                "breakdown: production=300 (sums to estimate 300)",
                "stop: auto-split rejected",
            ],
        ),
        (
            1000,
            "",
            [
                f"plan-over-size: auto-split rejected, {PR}500",
                "size: estimate=300 x1.6=480 (line 1000), criteria=2 (line 5)",
                "breakdown: production=300 (sums to estimate 300)",
                "stop: auto-split rejected",
            ],
        ),
    ],
    ids=["still-over", "line-raised-since", "line-raised-since-no-credit"],
)
def test_the_size_wake_of_a_rejected_split_audits_it_too(
    tmp_path: Path, max_lines: int, deletions: str, audit: list[str]
) -> None:
    flow = SplitFlow(tmp_path, fail_at=1)
    body = f"Estimate: 300\n{deletions}Breakdown: production=300\n\n{SPLIT_BODY}"
    assert flow.plan("500", "ac=met", body) == "auto-split"
    assert flow.state()["workflow_state"] == "plan-check"
    flow.intake_label = None
    flow.factory = replace(flow.factory, plan_max_lines=max_lines)

    flow.poll()

    assert flow.state()["workflow_state"] == "waiting-max"
    [wake] = size_wakes(flow)
    assert wake["detail"].splitlines()[: len(audit)] == audit
    assert wake["detail"].count("estimate=300") == 1
    if max_lines == 1000:
        assert _over_size(wake["detail"])["padded"] is None, "the dashboard calls this number over the cap"


def test_a_rejected_split_binds_its_inputs_and_a_fresh_review_still_names_the_first_stop(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path, fail_at=2)
    assert flow.plan("500", "ac=met", f"Estimate: 300\n\n{SPLIT_BODY}") == "auto-split"
    flow.intake_label = None
    flow.poll()
    [first] = size_wakes(flow)
    assert "parts already filed: #" in first["detail"].splitlines()[0]
    assert first["size_inputs"]["head"] == HEADS[0]
    flow.head = HEADS[1]

    assert flow.say("501", SLASH_GO, MAX) == STALE

    assert job_count(flow.queue, "build") == 0
    lines = size_wakes(flow)[-1]["detail"].splitlines()
    assert f"first stop: {first['detail'].splitlines()[0].removeprefix('plan-over-size: ')}" in lines
    assert flow.say("502", SLASH_GO, MAX) == "resumed-build"


def sized(tmp_path: Path, name: str, estimate: int, line: str = "") -> tuple[str, list[str]]:
    root = tmp_path / name
    root.mkdir()
    flow = SizeFlow(root)
    body = f"Estimate: {estimate}\n{line}\n\n{PLAN_BODY}"
    plain = f"Estimate: {estimate}\n\n{PLAN_BODY}"
    assert (plan_estimate(body), plan_deletions(body)) == (plan_estimate(plain), plan_deletions(plain))
    outcome = flow.plan("500", "ac=met", body)
    return outcome, [text for wake in size_wakes(flow) for text in wake["detail"].splitlines()]


@pytest.mark.parametrize(("estimate", "outcome"), [(250, "queued-plan-build"), (251, "waiting-max-size")])
def test_equal_totals_size_the_same_whatever_the_mix(tmp_path: Path, estimate: int, outcome: str) -> None:
    bulk = estimate - 51
    production_heavy = f"production={bulk} tests=40 fixtures=10 docs=1"
    fixture_heavy = f"production=11 tests=40 fixtures={bulk}"

    first, source_wake = sized(tmp_path, "production", estimate, f"Breakdown: {production_heavy}")
    second, fixture_wake = sized(tmp_path, "fixtures", estimate, f"Breakdown: {fixture_heavy}")

    assert first == second == outcome
    if outcome == "queued-plan-build":
        assert source_wake == fixture_wake == []
        return
    assert source_wake.pop(1) == f"breakdown: {production_heavy} (sums to estimate {estimate})"
    assert fixture_wake.pop(1) == f"breakdown: {fixture_heavy} (sums to estimate {estimate})"
    assert source_wake == fixture_wake


@pytest.mark.parametrize("estimate", [250, 251])
@pytest.mark.parametrize(
    ("line", "why"),
    [
        ("", "none given"),
        ("Breakdown:", "malformed"),
        ("Breakdown: production=200 other=51", "malformed"),
        ("Breakdown: tests=200 tests=51", "malformed"),
        ("Breakdown: production=256 tests=-5", "malformed"),
        ("Breakdown: tests=1,000", "malformed"),
        ("Breakdown: tests=1234567890", "malformed"),
        ("Breakdown: mostly fixtures", "malformed"),
        ("Breakdown: production=100 tests=100", "inconsistent: sums to 200, estimate 251"),
        ("Breakdown: production=100 tests=200", "inconsistent: sums to 300, estimate 251"),
    ],
    ids=[
        "old-plan", "bare", "unknown-key", "duplicate-key", "negative", "comma", "ten-digits", "words",
        "sum-under-the-line", "sum-over",
    ],
)
def test_an_unusable_breakdown_is_unavailable_and_never_sizes(
    tmp_path: Path, estimate: int, line: str, why: str
) -> None:
    outcome, wake = sized(tmp_path, "plan", estimate, line)

    if estimate == 250:
        assert (outcome, wake) == ("queued-plan-build", [])
        return
    assert outcome == "waiting-max-size"
    assert "\n".join(wake) == (
        f"plan-over-size: estimate=251 x1.6=402 (line 400), criteria=2 (line 5), {PR}500\n"
        f"breakdown: unavailable ({why})\nstop: padded 402 over line 400\n{SPLIT.strip()}"
    )


def _part(*criteria: str, title: str = "Cleanup", risk: str | None = None) -> SplitPart:
    return SplitPart(title, criteria, None, None, risk)


@pytest.mark.parametrize(
    "criterion",
    [
        "ac-1: Delete the dead cases in `tests/test_board.py` and tests/test_cards.py.",
        "ac-1: Rewrite docs/guide.md and tests/** fixtures.",
        "ac-1: Cite the plan at https://github.com/o/r/pull/1#issuecomment-2 and edit ./tests/test_a.py.",
    ],
    ids=["tests-only", "docs-and-glob", "url-ignored"],
)
def test_a_high_parent_files_a_pure_test_or_doc_part_low(criterion: str) -> None:
    assert _split_child_risk("high", _part(criterion), ()) == "low"


@pytest.mark.parametrize(
    "criterion",
    [
        "ac-1: Edit tests/test_a.py and lib/dispatch/plan.py.",
        "ac-1: Restart deploy/orch-waiter@.service.",
        "ac-1: Update .github/workflows/ci.yml.",
        "ac-1: Clean lib/ and tests/.",
        "ac-1: Run bin/orch from tests/test_a.py.",
        "ac-1: Edit factory.md for tests/test_a.py.",
        "ac-1: Ignore tests/out in .gitignore.",
        "ac-1: Delete the dead board tests.",
        "ac-1: Edit tests/../lib/dispatch/plan.py.",
        "ac-1: Edit tests_extra/foo.py.",
        "ac-1: Edit /tests/test_a.py.",
        "ac-1: Update tests/test_a.py and factory.md.",
        "ac-1: Update tests/test_a.py and pyproject.toml...",
        "ac-1: Does tests/test_a.py need orch.yml?",
        "ac-1: Update tests/test_a.py and every orch.*",
    ],
    ids=[
        "mixed-lib", "deploy", "github", "lib-dir", "extensionless", "root-md", "dotfile",
        "no-paths", "traversal", "prefix-spoof", "absolute", "root-file-period",
        "root-file-ellipsis", "root-file-question", "root-glob",
    ],
)
def test_a_high_parent_part_naming_any_other_path_or_none_stays_high(criterion: str) -> None:
    assert _split_child_risk("high", _part(criterion), ()) == "high"


@pytest.mark.parametrize(
    "block",
    [
        "- ac-1: Verify the fix with tests/test_a.py.\nTouches: lib/a.py, tests/test_a.py",
        "Scope: Write lib/a.py.\n- ac-1: Verify the fix with tests/test_a.py.",
        "Scope: Update Dockerfile and tests/test_a.py.\n- ac-1: Use the new base image.",
        "- ac-1: Use the new base image.\nTouches: Makefile, tests/test_a.py",
    ],
    ids=["touches-field", "scope", "extensionless-scope", "extensionless-touches"],
)
def test_a_production_write_outside_the_criteria_keeps_a_test_part_high(block: str) -> None:
    plan = f"## Proposed split\n### Fix\n{block}\n### Docs\n- ac-2: Edit docs/a.md.\n"
    part, _ = split_parts(plan)
    assert _split_child_risk("high", part, ()) == "high"


def test_a_path_in_the_part_title_counts() -> None:
    assert _split_child_risk("high", _part("ac-1: Tidy tests/test_a.py.", title="Touch lib/x.py"), ()) == "high"


@pytest.mark.parametrize(
    ("criterion", "hold"),
    [
        ("ac-1: Edit tests/security/test_auth.py.", ("tests/security/test_auth.py",)),
        ("ac-1: Edit tests/security/test_auth.py.", ("tests/security/**",)),
        ("ac-1: Rework tests/** fixtures.", ("tests/security/test_auth.py",)),
        ("ac-1: Rework tests/ fixtures.", ("tests/security/test_auth.py",)),
        ("ac-1: Rework tests/security fixtures.", ("tests/security/**",)),
        ("ac-1: Rework ./tests fixtures.", ("tests/security/test_auth.py",)),
        ("ac-1: Rework docs/internal.", ("docs/internal/",)),
        ("ac-1: Edit tests/./security/test_auth.py.", ("tests/security/**",)),
        ("ac-1: Edit tests//security/test_auth.py.", ("tests/security/test_auth.py",)),
    ],
    ids=["file", "glob-hold", "glob-part", "dir-part", "bare-dir", "dot-dir", "bare-dir-period",
         "dot-segment", "double-slash"],
)
def test_a_hold_path_keeps_a_test_part_high(criterion: str, hold: tuple[str, ...]) -> None:
    assert _split_child_risk("high", _part(criterion), hold) == "high"
    assert _split_child_risk("high", _part(criterion), ("lib/",)) == "low"


@pytest.mark.parametrize(("risk", "expected"), [("high", "high"), ("low", "low"), (None, "low")])
def test_a_low_parent_part_is_high_only_when_marked_high(risk: str | None, expected: str) -> None:
    assert _split_child_risk("low", _part("ac-1: Edit lib/x.py.", risk=risk), ()) == expected


def test_a_test_part_marked_high_under_a_high_parent_stays_high() -> None:
    assert _split_child_risk("high", _part("ac-1: Edit tests/test_a.py.", risk="high"), ()) == "high"


CALIBRATED_PARTS = (
    "## Proposed split\n### Tests\n- ac-1: Delete dead cases in tests/test_board.py.\nEstimate: 100\n"
    "### Code\n- ac-2: Edit lib/board.py.\nEstimate: 100\n"
)


def test_an_auto_split_files_a_pure_test_part_low_and_holds_the_rest_high(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path)

    assert flow.plan("500", "ac=met", estimated(600, CALIBRATED_PARTS)) == "auto-split"

    (_, tests_body, labels), (_, code_body, _) = flow.actions.issues.values()
    assert "Risk: low\nPlan first: no\n" in tests_body
    assert "Risk: high\nPlan first: no\n" in code_body
    assert parse_intake(tests_body, labels).defects == ()


def test_an_auto_split_keeps_a_held_test_part_high(tmp_path: Path) -> None:
    flow = SplitFlow(tmp_path)
    flow.factory = replace(flow.factory, hold=HoldConfig(paths=("tests/test_board.py",)))

    assert flow.plan("500", "ac=met", estimated(600, CALIBRATED_PARTS)) == "auto-split"

    assert all("Risk: high\n" in body for _, body, _ in flow.actions.issues.values())


JOURNEY_PARTS = (
    "## Proposed split\n\n"
    "### Export zip\n- ac-1: qa(bulk-export): Export writes a zip.\n\nEstimate: 140\n\n"
    "### Export list\n- ac-2: qa(bulk-export): Export lists the notes.\n\nEstimate: 160\n"
)
JOURNEY_PARENT = (
    "Risk: high\nPlan first: no\nDepends on: none\nFeatures: new:bulk-export\n\n## Acceptance criteria\n\n"
    "- qa(bulk-export): Export writes a zip.\n- qa(bulk-export): Export lists the notes.\n"
)


class JourneySplitFlow(SplitFlow):
    def snapshot(self) -> TrackedTicket:
        return replace(super().snapshot(), issue_body=JOURNEY_PARENT)


def test_only_the_first_filed_child_adds_the_journey_its_successor_uses(tmp_path: Path) -> None:
    flow = JourneySplitFlow(tmp_path)
    plan = f"## Plan\n- ac-1: zip.\n- ac-2: list.\n\n{JOURNEY_PARTS}\n## Out of scope\nNothing.\n"

    assert flow.plan("500", "ac=met", estimated(300, plan)) == "auto-split"

    (_, first, _), (_, second, _) = flow.actions.issues.values()
    assert "Features: new:bulk-export\n" in first
    assert "Depends on: #300" in second and "Features: bulk-export\n" in second
