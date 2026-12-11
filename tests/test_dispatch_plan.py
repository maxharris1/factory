from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.brief import render_brief
from lib.dispatch.plan import plan_mode_of, plan_slot_for
from lib.dispatcher import Dispatcher, TrackedTicket
from lib.factory_md import FactoryConfig, FactoryContext, FactoryRouting, load_factory_md
from lib.orch_yml import Approvals
from lib.queue import Job, SQLiteJobQueue
from lib.role_router import central_routing, resolve_slot, routing_argv_for_detail
from tests.test_brief import FACTORY_ROOT
from tests.test_feeder import issue as feeder_issue, make_feeder
from tests.test_feeder_template import body as feeder_body
from tests.test_dispatcher import (
    ANSWERS,
    GO,
    PLAN,
    QUESTIONS,
    RETRY,
    TRUSTED_LOGINS,
    VERDICT,
    FakeGrokDelivery,
    FakeReviewActions,
    comment,
    handled_outcome,
    setup,
    ticket,
)
from tests.test_plan_size import CUSTOM, SizeFlow, estimated
from tests.test_resume_plan import ResumeFlow
from tests.test_rounds_and_caps import HEADS, round_of

FLAG = (
    "Size flag: the PR changes {changed_lines} lines, over both the plan's estimate of {estimate} x{factor} "
    "({padded}) and the {max_lines}-line plan line. It is not a finding and does not block. Use the estimate in "
    "your closing `Size:` line."
)


class Lines(ResumeFlow):
    changed_lines: int | None = None

    def snapshot(self) -> TrackedTicket:
        return replace(super().snapshot(), changed_lines=self.changed_lines)


class Sized(Lines, SizeFlow):
    pass


def review(flow: Lines, changed_lines: int | None) -> Job:
    flow.finish_with("build-done")
    flow.changed_lines = changed_lines
    assert flow.ready(HEADS[1]) == "queued-review"
    job = flow.queue.claim("codex")
    assert job is not None and job.request.action == "review"
    return job


def planned_review(
    tmp_path: Path, estimate: int, changed_lines: int | None, **settings: float
) -> tuple[Sized, Job]:
    flow = Sized(tmp_path, **settings)
    assert flow.plan("500", "ac=met", estimated(estimate)) == "queued-plan-build"
    return flow, review(flow, changed_lines)


def size_flag(job: Job) -> dict | None:
    return json.loads(job.request.detail or "{}").get("size_flag")


def brief(flow: Sized, job: Job) -> str:
    context = FactoryContext(config=flow.factory, body="")
    return render_brief(job, bot="codex-bot", factory_root=FACTORY_ROOT, context=context)


@pytest.mark.parametrize(
    ("settings", "estimate", "changed_lines", "flag"),
    [
        ({}, 250, 401, FLAG.format(changed_lines=401, estimate=250, factor="1.6", padded=400, max_lines=400)),
        (CUSTOM, 80, 101, FLAG.format(changed_lines=101, estimate=80, factor="1.25", padded=100, max_lines=100)),
    ],
)
def test_a_ready_far_over_its_estimate_carries_the_flag_into_the_review_brief(
    tmp_path: Path, settings: dict, estimate: int, changed_lines: int, flag: str
) -> None:
    flow, job = planned_review(tmp_path, estimate, changed_lines, **settings)

    assert size_flag(job) == {
        "changed_lines": changed_lines,
        "estimate": estimate,
        "padding_factor": flow.factory.plan_padding_factor,
        "max_lines": flow.factory.plan_max_lines,
    }
    assert brief(flow, job).count(flag) == 1


def test_the_review_advisory_keeps_the_padding_the_ready_was_judged_on(tmp_path: Path) -> None:
    flow, job = planned_review(tmp_path, 80, 101, **CUSTOM)
    flow.factory = replace(flow.factory, plan_padding_factor=1.6)

    text = brief(flow, job)

    assert text.count(FLAG.format(changed_lines=101, estimate=80, factor="1.25", padded=100, max_lines=100)) == 1
    assert "x1.6" not in text


@pytest.mark.parametrize(
    ("settings", "estimate", "changed_lines"),
    [({}, 250, 400), ({}, 100, 390), ({}, 250, None), (CUSTOM, 80, 100)],
)
def test_a_ready_within_the_line_or_of_unknown_size_has_no_flag(
    tmp_path: Path, settings: dict, estimate: int, changed_lines: int | None
) -> None:
    flow, job = planned_review(tmp_path, estimate, changed_lines, **settings)

    assert size_flag(job) is None
    assert "Size flag:" not in brief(flow, job)


@pytest.mark.parametrize(
    ("changed_lines", "flag"),
    [(640, None), (641, {"changed_lines": 641, "estimate": 400, "padding_factor": 1.6, "max_lines": 400})],
)
def test_a_plan_parked_for_size_and_resumed_is_judged_on_its_padded_estimate(
    tmp_path: Path, changed_lines: int, flag: dict | None
) -> None:
    flow = Sized(tmp_path)
    assert flow.plan("500", "ac=met", estimated(400)) == "waiting-max-size"
    assert flow.say("501", ANSWERS, "grok-login") == "resumed-build"

    assert size_flag(review(flow, changed_lines)) == flag


@pytest.mark.parametrize("changed_lines", [120, None])
def test_a_review_records_the_changed_lines_of_the_head_it_reviews(
    tmp_path: Path, changed_lines: int | None
) -> None:
    _, job = planned_review(tmp_path, 250, changed_lines)
    detail = json.loads(job.request.detail or "{}")

    assert detail.get("changed_lines") == changed_lines
    assert ("changed_lines" in detail) is (changed_lines is not None)


def test_a_ticket_built_without_a_plan_has_no_flag(tmp_path: Path) -> None:
    flow = Lines(tmp_path, enabled=True)
    assert flow.say("1", GO.format(state="building"), "grok-login") == "queued-build"

    assert size_flag(review(flow, 900)) is None


@pytest.mark.parametrize("changed_lines", [400, 401])
def test_the_flag_does_not_change_how_an_approve_is_handled(tmp_path: Path, changed_lines: int) -> None:
    flow, job = planned_review(tmp_path, 250, changed_lines)
    flow.queue.finish(job.id, owner="codex", handoff_comment_id="verdict-1")
    approve = VERDICT.format(round=round_of(job), head=HEADS[1], verdict="APPROVE", risk="high")

    assert flow.post("verdict-1", approve, "codex-login") == "merged"
    assert flow.state()["workflow_state"] == "merged"


def _brief_comment(plan_mode: str | None = None, *, body_extra: str = "") -> str:
    mode_line = f"- Plan mode: {plan_mode}\n" if plan_mode is not None else ""
    return (
        "<!-- orch:v1 kind=brief from=grok-bot role=orchestrator risk=low -->\n"
        "**Brief for #42: Light plan routing** (factory feeder)\n\n"
        "- Risk: low (from the ticket's Risk line)\n"
        "- Start: planning (the ticket touches 2-3 files, so it starts with a light plan)\n"
        f"{mode_line}"
        "- Builder: claude; reviewer: codex\n\n"
        "### Acceptance criteria\n"
        "- It works.\n\n"
        "### Ticket\n"
        "```\n"
        f"{body_extra}"
        "```\n"
    )


@pytest.mark.parametrize(
    ("brief_text", "expected"),
    [
        (_brief_comment("light"), "light"),
        (_brief_comment("full"), "full"),
        (_brief_comment(None), "full"),
        (None, "full"),
        (_brief_comment(None, body_extra="- Plan mode: light\n"), "full"),
        (_brief_comment("fast"), "full"),
    ],
    ids=["light", "full", "absent", "none", "below-heading-ignored", "invalid-value"],
)
def test_plan_mode_of_parses_header_before_headings_only(
    brief_text: str | None, expected: str
) -> None:
    assert plan_mode_of(brief_text) == expected


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("light", "plan:light"), ("full", "plan"), (None, "plan"), ("other", "plan")],
)
def test_plan_slot_for_maps_mode_to_routing_slot(mode: str | None, expected: str) -> None:
    assert plan_slot_for(mode) == expected


def test_light_plan_dispatches_on_plan_light_slot_and_keeps_build_slot(tmp_path: Path) -> None:
    config, _ = load_factory_md(Path(__file__).resolve().parents[1] / "factory.md")
    central = central_routing()
    light = resolve_slot("plan:light", routing=central, factory=config)
    build_slot = resolve_slot("build", routing=central, factory=config)
    assert light.effort == "medium"

    dispatcher, queue = setup(tmp_path)
    brief_comment = comment("brief-1", _brief_comment("light"), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    dispatcher.process(ticket(brief_comment, go, factory_config=config))

    plan_job = queue.claim(light.harness)
    assert plan_job is not None and plan_job.request.action == "plan"
    detail = json.loads(plan_job.request.detail or "{}")
    assert detail["plan_mode"] == "light"
    assert detail["routing"]["plan_model"] == light.model
    assert detail["routing"]["plan_effort"] == "medium"
    assert (detail["routing"]["builder_model"], detail["routing"]["builder_effort"]) == (
        build_slot.model,
        build_slot.effort,
    )
    assert routing_argv_for_detail(
        ["claude", "-p"], harness=plan_job.request.recipient, detail=plan_job.request.detail
    ) == ["claude", "-p", "--model", light.model, "--effort", "medium"]

    rendered = render_brief(
        plan_job, bot=f"{plan_job.request.recipient}-bot", factory_root=FACTORY_ROOT, context=None
    )
    assert "Write the light plan yourself in one pass." in rendered

    queue.finish(plan_job.id, owner=light.harness, handoff_comment_id="plan-1")
    plan_done = comment(
        "plan-1",
        f"<!-- orch:v1 kind=plan from={light.harness}-bot role=builder round=1/2 ac=met -->\n"
        + estimated(40),
        author=f"{light.harness}-login",
        created_at=3,
    )
    dispatcher.process(ticket(brief_comment, go, plan_done, factory_config=config))

    build_job = queue.claim(build_slot.harness)
    assert build_job is not None and build_job.request.action == "build"
    assert routing_argv_for_detail(
        ["claude", "-p"], harness=build_job.request.recipient, detail=build_job.request.detail
    ) == ["claude", "-p", "--model", build_slot.model, "--effort", build_slot.effort]


def test_light_plan_round_two_preserves_plan_mode_and_effort_without_brief(tmp_path: Path) -> None:
    config, _ = load_factory_md(Path(__file__).resolve().parents[1] / "factory.md")
    dispatcher, queue = setup(tmp_path)
    brief_comment = comment("brief-1", _brief_comment("light"), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    dispatcher.process(ticket(brief_comment, go, factory_config=config))

    first = queue.claim("claude")
    assert first is not None and first.request.action == "plan"
    queue.finish(first.id, owner="claude", handoff_comment_id="plan-1")

    gap = comment(
        "plan-1",
        PLAN.format(round=1, ac="unmet").replace(" -->", " unsat=ac-1 -->"),
        author="claude-login",
        created_at=3,
    )
    dispatcher.process(ticket(go, gap, factory_config=config))

    second = queue.claim("claude")
    assert second is not None and second.request.action == "plan"
    detail = json.loads(second.request.detail or "{}")
    assert detail["plan_round"] == 2
    assert detail["plan_mode"] == "light"
    assert detail["routing"]["plan_effort"] == "medium"


@pytest.mark.parametrize("brief_mode", ["light", None], ids=["fallback-light-brief", "fallback-legacy-brief"])
def test_plan_round_two_falls_back_to_brief_when_prior_job_lacks_plan_mode(
    tmp_path: Path, brief_mode: str | None
) -> None:
    config, _ = load_factory_md(Path(__file__).resolve().parents[1] / "factory.md")
    dispatcher, queue = setup(tmp_path)
    brief_comment = comment("brief-1", _brief_comment(brief_mode), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    dispatcher.process(ticket(brief_comment, go, factory_config=config))

    first = queue.claim("claude")
    assert first is not None and first.request.action == "plan"
    stripped = json.loads(first.request.detail or "{}")
    stripped.pop("plan_mode", None)
    with queue.connect() as connection:
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?",
            (json.dumps(stripped, separators=(",", ":"), sort_keys=True), first.id),
        )
        connection.commit()
    queue.finish(first.id, owner="claude", handoff_comment_id="plan-1")

    gap = comment("plan-1", PLAN.format(round=1, ac="unmet"), author="claude-login", created_at=3)
    dispatcher.process(ticket(brief_comment, go, gap, factory_config=config))

    second = queue.claim("claude")
    assert second is not None and second.request.action == "plan"
    detail = json.loads(second.request.detail or "{}")
    assert detail["plan_mode"] == (brief_mode or "full")


@pytest.mark.parametrize("brief_mode", ["full", None], ids=["explicit-full", "legacy-no-header"])
def test_full_plan_keeps_full_mode_and_high_effort(tmp_path: Path, brief_mode: str | None) -> None:
    config, _ = load_factory_md(Path(__file__).resolve().parents[1] / "factory.md")
    full = resolve_slot("plan", routing=central_routing(), factory=config)
    assert full.effort == "high"

    dispatcher, queue = setup(tmp_path)
    brief_comment = comment("brief-1", _brief_comment(brief_mode), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    dispatcher.process(ticket(brief_comment, go, factory_config=config))

    plan_job = queue.claim(full.harness)
    assert plan_job is not None and plan_job.request.action == "plan"
    detail = json.loads(plan_job.request.detail or "{}")
    assert detail["plan_mode"] == "full"
    assert detail["routing"]["plan_effort"] == "high"
    rendered = render_brief(
        plan_job, bot=f"{plan_job.request.recipient}-bot", factory_root=FACTORY_ROOT, context=None
    )
    assert "Write the light plan yourself in one pass." not in rendered


def _factory_config() -> FactoryConfig:
    config, _ = load_factory_md(Path(__file__).resolve().parents[1] / "factory.md")
    return config


def _assert_plan_routing(
    job: Job, config: FactoryConfig, expected_mode: str, expected_effort: str
) -> dict:
    slot = resolve_slot(plan_slot_for(expected_mode), routing=central_routing(), factory=config)
    detail = json.loads(job.request.detail or "{}")
    assert detail["plan_mode"] == expected_mode
    assert detail["routing"]["plan_effort"] == expected_effort
    assert detail["routing"]["plan_model"] == slot.model
    assert routing_argv_for_detail(
        ["claude", "-p"], harness=job.request.recipient, detail=job.request.detail
    ) == ["claude", "-p", "--model", slot.model, "--effort", expected_effort]
    return detail


def _setup_with_approver(tmp_path: Path) -> tuple[Dispatcher, SQLiteJobQueue]:
    path = tmp_path / "d.db"
    queue = SQLiteJobQueue(path, clock=lambda: 100.0)
    dispatcher = Dispatcher(
        path,
        queue,
        trusted_logins=TRUSTED_LOGINS,
        review_actions=FakeReviewActions(),
        grok_delivery=FakeGrokDelivery(),
        approvals=Approvals(logins=frozenset({"grok-login"})),
    )
    return dispatcher, queue


@pytest.mark.parametrize(
    ("initial_mode", "replacement_mode", "expected_mode", "expected_effort"),
    [
        ("full", "light", "full", "high"),
        ("light", "full", "light", "medium"),
        ("light", None, "light", "medium"),
    ],
    ids=["full-then-light-brief", "light-then-full-brief", "light-then-missing-brief"],
)
def test_resumed_plan_after_answers_keeps_plan_mode_and_slot(
    tmp_path: Path,
    initial_mode: str,
    replacement_mode: str | None,
    expected_mode: str,
    expected_effort: str,
) -> None:
    config = _factory_config()
    dispatcher, queue = setup(tmp_path)
    brief_1 = comment("brief-1", _brief_comment(initial_mode), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    dispatcher.process(ticket(brief_1, go, factory_config=config))

    first = queue.claim("claude")
    assert first is not None and first.request.action == "plan"
    queue.finish(first.id, owner="claude", handoff_comment_id="3")

    question = comment("3", QUESTIONS, author="claude-login", created_at=3)
    answer = comment("ans-1", ANSWERS, author="grok-login", created_at=5)
    comments = [go, question, answer]
    if replacement_mode is not None:
        brief_2 = comment("brief-2", _brief_comment(replacement_mode), author="grok-login", created_at=4)
        comments = [brief_1, go, question, brief_2, answer]
    dispatcher.process(ticket(*comments, factory_config=config))

    assert handled_outcome(queue, "ans-1") == "resumed-plan"
    resumed = queue.claim("claude")
    assert resumed is not None and resumed.request.action == "plan"
    _assert_plan_routing(resumed, config, expected_mode, expected_effort)


@pytest.mark.parametrize(
    ("initial_mode", "replacement_mode", "expected_mode", "expected_effort"),
    [
        ("full", "light", "full", "high"),
        ("light", "full", "light", "medium"),
    ],
    ids=["full-then-light-brief", "light-then-full-brief"],
)
def test_resumed_plan_after_approver_slash_go_keeps_plan_mode_and_slot(
    tmp_path: Path,
    initial_mode: str,
    replacement_mode: str,
    expected_mode: str,
    expected_effort: str,
) -> None:
    config = _factory_config()
    dispatcher, queue = _setup_with_approver(tmp_path)
    brief_1 = comment("brief-1", _brief_comment(initial_mode), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    dispatcher.process(ticket(brief_1, go, factory_config=config))

    first = queue.claim("claude")
    assert first is not None and first.request.action == "plan"
    queue.finish(first.id, owner="claude", handoff_comment_id="3")

    question = comment("3", QUESTIONS, author="claude-login", created_at=3)
    brief_2 = comment("brief-2", _brief_comment(replacement_mode), author="grok-login", created_at=4)
    slash_go = comment("go-2", "/go\nKeep going.", author="grok-login", created_at=5)
    dispatcher.process(ticket(brief_1, go, question, brief_2, slash_go, factory_config=config))

    assert handled_outcome(queue, "go-2") == "resumed-plan"
    resumed = queue.claim("claude")
    assert resumed is not None and resumed.request.action == "plan"
    _assert_plan_routing(resumed, config, expected_mode, expected_effort)


@pytest.mark.parametrize("via", ["answers", "plan-gap"])
def test_legacy_plan_without_plan_mode_reconciles_slot_to_light_brief(
    tmp_path: Path, via: str
) -> None:
    config = _factory_config()
    dispatcher, queue = setup(tmp_path)
    brief_legacy = comment("brief-1", _brief_comment(None), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    dispatcher.process(ticket(brief_legacy, go, factory_config=config))

    first = queue.claim("claude")
    assert first is not None and first.request.action == "plan"
    stripped = json.loads(first.request.detail or "{}")
    assert stripped["routing"]["plan_effort"] == "high"
    stripped.pop("plan_mode", None)
    with queue.connect() as connection:
        connection.execute(
            "UPDATE jobs SET detail = ? WHERE id = ?",
            (json.dumps(stripped, separators=(",", ":"), sort_keys=True), first.id),
        )
        connection.commit()

    brief_light = comment("brief-2", _brief_comment("light"), author="grok-login", created_at=4)
    if via == "answers":
        queue.finish(first.id, owner="claude", handoff_comment_id="3")
        question = comment("3", QUESTIONS, author="claude-login", created_at=3)
        answer = comment("ans-1", ANSWERS, author="grok-login", created_at=5)
        dispatcher.process(ticket(brief_legacy, go, question, brief_light, answer, factory_config=config))
        assert handled_outcome(queue, "ans-1") == "resumed-plan"
    else:
        queue.finish(first.id, owner="claude", handoff_comment_id="plan-1")
        gap = comment("plan-1", PLAN.format(round=1, ac="unmet"), author="claude-login", created_at=5)
        dispatcher.process(ticket(brief_legacy, go, brief_light, gap, factory_config=config))
        assert handled_outcome(queue, "plan-1") == "queued-plan-gap"

    second = queue.claim("claude")
    assert second is not None and second.request.action == "plan"
    _assert_plan_routing(second, config, "light", "medium")


@pytest.mark.parametrize(
    ("initial_mode", "replacement_mode", "expected_mode", "expected_effort"),
    [
        ("full", "light", "full", "high"),
        ("light", "full", "light", "medium"),
    ],
    ids=["full-then-light-brief", "light-then-full-brief"],
)
def test_plan_gap_round_two_keeps_plan_mode_and_slot_with_replacement_brief(
    tmp_path: Path,
    initial_mode: str,
    replacement_mode: str,
    expected_mode: str,
    expected_effort: str,
) -> None:
    config = _factory_config()
    dispatcher, queue = setup(tmp_path)
    brief_1 = comment("brief-1", _brief_comment(initial_mode), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    dispatcher.process(ticket(brief_1, go, factory_config=config))

    first = queue.claim("claude")
    assert first is not None and first.request.action == "plan"
    queue.finish(first.id, owner="claude", handoff_comment_id="plan-1")

    brief_2 = comment("brief-2", _brief_comment(replacement_mode), author="grok-login", created_at=3)
    gap = comment("plan-1", PLAN.format(round=1, ac="unmet"), author="claude-login", created_at=4)
    dispatcher.process(ticket(brief_1, go, brief_2, gap, factory_config=config))

    assert handled_outcome(queue, "plan-1") == "queued-plan-gap"
    second = queue.claim("claude")
    assert second is not None and second.request.action == "plan"
    detail = _assert_plan_routing(second, config, expected_mode, expected_effort)
    assert detail["plan_round"] == 2


@pytest.mark.parametrize(
    ("initial_mode", "replacement_mode", "expected_mode", "expected_effort"),
    [
        ("light", "full", "light", "medium"),
        ("light", None, "light", "medium"),
        ("full", "light", "full", "high"),
    ],
    ids=["light-then-full-brief", "light-then-missing-brief", "full-then-light-brief"],
)
def test_retry_after_stuck_plan_gaps_keeps_plan_mode_and_slot(
    tmp_path: Path,
    initial_mode: str,
    replacement_mode: str | None,
    expected_mode: str,
    expected_effort: str,
) -> None:
    config = _factory_config()
    dispatcher, queue = setup(tmp_path)
    brief_1 = comment("brief-1", _brief_comment(initial_mode), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    thread = [brief_1, go]
    dispatcher.process(ticket(*thread, factory_config=config))

    for round_number in (1, 2):
        plan_job = queue.claim("claude")
        assert plan_job is not None and plan_job.request.action == "plan"
        gap_id = f"plan-gap-{round_number}"
        queue.finish(plan_job.id, owner="claude", handoff_comment_id=gap_id)
        thread.append(
            comment(
                gap_id,
                PLAN.format(round=round_number, ac="unmet"),
                author="claude-login",
                created_at=2 + round_number,
            )
        )
        dispatcher.process(ticket(*thread, factory_config=config))

    assert handled_outcome(queue, "plan-gap-2") == "stuck-plan-gaps"
    retry_comment = comment(
        "retry-1",
        RETRY.format(reason="Max: retry plan.\n"),
        author="grok-login",
        created_at=50,
    )
    if replacement_mode is None:
        retry_thread = [*thread[1:], retry_comment]
    else:
        brief_2 = comment("brief-2", _brief_comment(replacement_mode), author="grok-login", created_at=40)
        retry_thread = [*thread, brief_2, retry_comment]
    dispatcher.process(ticket(*retry_thread, factory_config=config))

    assert handled_outcome(queue, "retry-1") == "queued-retry-plan"
    retried = queue.claim("claude")
    assert retried is not None and retried.request.action == "plan"
    _assert_plan_routing(retried, config, expected_mode, expected_effort)


@pytest.mark.parametrize(
    ("initial_mode", "replacement_mode", "expected_mode", "expected_effort"),
    [
        ("light", "full", "light", "medium"),
        ("light", None, "light", "medium"),
        ("full", "light", "full", "high"),
    ],
    ids=["light-then-full-brief", "light-then-missing-brief", "full-then-light-brief"],
)
def test_retry_unlanded_plan_keeps_plan_mode_and_slot(
    tmp_path: Path,
    initial_mode: str,
    replacement_mode: str | None,
    expected_mode: str,
    expected_effort: str,
) -> None:
    config = _factory_config()
    dispatcher, queue = setup(tmp_path)
    brief_1 = comment("brief-1", _brief_comment(initial_mode), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    dispatcher.process(ticket(brief_1, go, factory_config=config))

    first = queue.claim("claude")
    assert first is not None and first.request.action == "plan"
    queue.finish(first.id, owner="claude", handoff_comment_id="missing-plan-1")

    retry_comment = comment(
        "retry-1",
        RETRY.format(reason="Max: retry unlanded plan.\n"),
        author="grok-login",
        created_at=50,
    )
    if replacement_mode is None:
        retry_thread = [go, retry_comment]
    else:
        brief_2 = comment("brief-2", _brief_comment(replacement_mode), author="grok-login", created_at=40)
        retry_thread = [brief_1, go, brief_2, retry_comment]
    dispatcher.process(ticket(*retry_thread, factory_config=config))

    assert handled_outcome(queue, "retry-1") == "queued-retry-plan"
    retried = queue.claim("claude")
    assert retried is not None and retried.request.action == "plan"
    _assert_plan_routing(retried, config, expected_mode, expected_effort)


def test_unrouted_repo_light_plan_uses_plan_light_slot_and_preserves_legacy_build_routing(
    tmp_path: Path,
) -> None:
    tracy_path = Path(__file__).resolve().parents[1] / "examples" / "tracy" / "factory.md"
    tracy_text = tracy_path.read_text(encoding="utf-8")
    config, _ = load_factory_md(tracy_path)
    assert config.routing is None
    light = resolve_slot("plan:light", routing=central_routing(), factory=config)
    assert light.effort == "medium"

    feeder, _, github, _ = make_feeder(tmp_path / "feeder", factory_text=tracy_text)
    github.issues["owner/app"] = [
        feeder_issue(7, body=feeder_body(extra="Touches: lib/a.py, lib/b.py, lib/c.py"), template=False)
    ]
    assert len(feeder.feed_once().fed) == 1

    posted = github.posted[("owner/app", 501)]
    thread = [
        comment(item.id, item.body, author="grok-login", created_at=index + 1)
        for index, item in enumerate(posted)
    ]
    dispatcher, queue = setup(tmp_path / "dispatch")
    dispatcher.process(ticket(*thread, factory_config=config))

    plan_job = queue.claim("claude")
    assert plan_job is not None and plan_job.request.action == "plan"
    detail = json.loads(plan_job.request.detail or "{}")
    assert detail["plan_mode"] == "light"
    assert detail["routing"]["planner"] == "claude"
    assert routing_argv_for_detail(
        ["claude", "-p", "--effort", "high"], harness="claude", detail=plan_job.request.detail
    ) == ["claude", "-p", "--model", light.model, "--effort", "medium"]

    queue.finish(plan_job.id, owner="claude", handoff_comment_id="q-1")
    thread.extend(
        [
            comment("q-1", QUESTIONS, author="claude-login", created_at=10),
            comment("ans-1", ANSWERS, author="grok-login", created_at=11),
        ]
    )
    dispatcher.process(ticket(*thread, factory_config=config))

    assert handled_outcome(queue, "ans-1") == "resumed-plan"
    resumed_job = queue.claim("claude")
    assert resumed_job is not None and resumed_job.request.action == "plan"
    resumed_detail = json.loads(resumed_job.request.detail or "{}")
    assert resumed_detail["plan_mode"] == "light"
    assert resumed_detail["routing"]["planner"] == "claude"
    assert routing_argv_for_detail(
        ["claude", "-p", "--effort", "high"], harness="claude", detail=resumed_job.request.detail
    ) == ["claude", "-p", "--model", light.model, "--effort", "medium"]

    queue.finish(resumed_job.id, owner="claude", handoff_comment_id="plan-1")
    thread.append(
        comment("plan-1", PLAN.format(round=1, ac="unmet"), author="claude-login", created_at=12)
    )
    dispatcher.process(ticket(*thread, factory_config=config))

    assert handled_outcome(queue, "plan-1") == "queued-plan-gap"
    round2_job = queue.claim("claude")
    assert round2_job is not None and round2_job.request.action == "plan"
    round2_detail = json.loads(round2_job.request.detail or "{}")
    assert round2_detail["plan_round"] == 2
    assert round2_detail["plan_mode"] == "light"
    assert round2_detail["routing"]["planner"] == "claude"
    assert routing_argv_for_detail(
        ["claude", "-p", "--effort", "high"], harness="claude", detail=round2_job.request.detail
    ) == ["claude", "-p", "--model", light.model, "--effort", "medium"]

    queue.finish(round2_job.id, owner="claude", handoff_comment_id="plan-2")
    thread.append(
        comment(
            "plan-2",
            "<!-- orch:v1 kind=plan from=claude-bot role=builder round=2/2 ac=met -->\n"
            + estimated(40),
            author="claude-login",
            created_at=13,
        )
    )
    dispatcher.process(ticket(*thread, factory_config=config))

    build_job = queue.claim("claude")
    assert build_job is not None and build_job.request.action == "build"
    assert routing_argv_for_detail(
        ["claude", "-p", "--effort", "high"], harness="claude", detail=build_job.request.detail
    ) == ["claude", "-p", "--effort", "high"]


@pytest.mark.parametrize(
    "touches",
    [
        "Touches: lib/a.py, lib/b.py",
        "Touches: lib/a.py, lib/b.py, tests/test_a.py",
    ],
    ids=["two-prod", "two-prod-one-test"],
)
def test_unrouted_repo_two_prod_touches_dispatches_build_without_light_plan(
    tmp_path: Path, touches: str
) -> None:
    tracy_path = Path(__file__).resolve().parents[1] / "examples" / "tracy" / "factory.md"
    tracy_text = tracy_path.read_text(encoding="utf-8")
    config, _ = load_factory_md(tracy_path)

    feeder, _, github, _ = make_feeder(tmp_path / "feeder", factory_text=tracy_text)
    github.issues["owner/app"] = [
        feeder_issue(7, body=feeder_body(extra=touches), template=False)
    ]
    assert len(feeder.feed_once().fed) == 1

    posted = github.posted[("owner/app", 501)]
    thread = [
        comment(item.id, item.body, author="grok-login", created_at=index + 1)
        for index, item in enumerate(posted)
    ]
    dispatcher, queue = setup(tmp_path / "dispatch")
    dispatcher.process(ticket(*thread, factory_config=config))

    build_job = queue.claim("claude")
    assert build_job is not None and build_job.request.action == "build"


def test_unrouted_repo_with_legacy_cursor_reviewer_model_hint_survives_light_plan(
    tmp_path: Path,
) -> None:
    tracy_path = Path(__file__).resolve().parents[1] / "examples" / "tracy" / "factory.md"
    tracy_config, _ = load_factory_md(tracy_path)
    config = replace(tracy_config, reviewer_harness="cursor", reviewer_model="gpt-5")
    assert config.routing is None

    dispatcher, queue = setup(tmp_path)
    brief_comment = comment("brief-1", _brief_comment("light"), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    dispatcher.process(ticket(brief_comment, go, factory_config=config))

    plan_job = queue.claim("claude")
    assert plan_job is not None and plan_job.request.action == "plan"
    detail = json.loads(plan_job.request.detail or "{}")
    assert detail["plan_mode"] == "light"
    assert detail["routing"]["planner"] == "claude"
    assert detail["routing"]["plan_effort"] == "medium"

    queue.finish(plan_job.id, owner="claude", handoff_comment_id="plan-1")
    plan_done = comment(
        "plan-1",
        "<!-- orch:v1 kind=plan from=claude-bot role=builder round=1/2 ac=met -->\n"
        + estimated(40),
        author="claude-login",
        created_at=3,
    )
    dispatcher.process(ticket(brief_comment, go, plan_done, factory_config=config))

    build_job = queue.claim("claude")
    assert build_job is not None and build_job.request.action == "build"
    assert routing_argv_for_detail(
        ["claude", "-p", "--effort", "high"], harness="claude", detail=build_job.request.detail
    ) == ["claude", "-p", "--effort", "high"]


def test_light_plan_downgrades_to_full_when_builder_harness_has_no_plan_light_slot(
    tmp_path: Path,
) -> None:
    config = _factory_config()
    dispatcher, queue = setup(tmp_path)
    brief_comment = comment("brief-1", _brief_comment("light"), author="grok-login", created_at=1)
    go = comment(
        "go-1",
        GO.format(state="planning").replace(" -->", " builder=cursor reviewer=codex -->"),
        author="grok-login",
        created_at=2,
    )
    dispatcher.process(ticket(brief_comment, go, factory_config=config))

    plan_job = queue.claim("cursor")
    assert plan_job is not None and plan_job.request.action == "plan"
    detail = json.loads(plan_job.request.detail or "{}")
    assert detail["plan_mode"] == "full"
    rendered = render_brief(plan_job, bot="cursor-bot", factory_root=FACTORY_ROOT, context=None)
    assert "Write the light plan yourself in one pass." not in rendered


@pytest.mark.parametrize(
    "case",
    ["override-excludes-builder", "central-missing-routed", "central-missing-unrouted"],
)
def test_light_plan_downgrades_to_full_when_light_slot_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "override-excludes-builder":
        from lib.role_router import Candidate, central_routing

        base = _factory_config()
        assert base.routing is not None
        central = central_routing()
        assert central is not None
        edited = replace(
            central,
            roles={**central.roles, "plan:light": (Candidate("codex", "gpt-6.2-astra", "medium"),)},
        )
        monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: edited)
        config = base
    elif case == "central-missing-routed":
        config = _factory_config()
        monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: None)
    else:
        tracy_path = Path(__file__).resolve().parents[1] / "examples" / "tracy" / "factory.md"
        config, _ = load_factory_md(tracy_path)
        monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: None)

    dispatcher, queue = setup(tmp_path)
    brief_comment = comment("brief-1", _brief_comment("light"), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    dispatcher.process(ticket(brief_comment, go, factory_config=config))

    plan_job = queue.claim("claude")
    assert plan_job is not None and plan_job.request.action == "plan"
    detail = json.loads(plan_job.request.detail or "{}")
    assert detail["plan_mode"] == "full"
    if case == "override-excludes-builder":
        assert detail["routing"]["plan_effort"] == "high"
    rendered = render_brief(plan_job, bot="claude-bot", factory_root=FACTORY_ROOT, context=None)
    assert "Write the light plan yourself in one pass." not in rendered


def test_explicit_plan_shares_route_plan_independently_of_builder(tmp_path):
    from lib import routing_settings
    from lib.role_router import central_routing, draw, GuardFacts, TicketFacts

    central = central_routing()
    assert central is not None
    mix = routing_settings.parse_override(
        {
            "claude": {"difficulty": "any", "build": 100, "review": 0, "plan": 0, "orchestrate": 100, "qa": 100},
            "codex": {"difficulty": "any", "build": 0, "review": 100, "plan": 100, "orchestrate": 0, "qa": 0},
        },
        central,
    )
    table = mix.table(version=1)
    assert table.has_role_shares("plan")
    d = draw(
        "plan", TicketFacts("owner/repo", 42, risk="low", plan_first=False),
        table, central.roles["plan"], {}, shares=central.shares,
    )
    assert d is not None and d.picked and d.harness == "codex"
    d_qa = draw(
        "qa", TicketFacts("owner/repo", 42, risk="low", plan_first=False),
        table, central.roles["qa"], {}, shares=central.shares,
    )
    assert d_qa is not None and d_qa.picked and d_qa.harness == "claude"

    config, _ = load_factory_md(Path(__file__).resolve().parents[1] / "factory.md")
    config = replace(config, routing=replace(config.routing, budget="medium")) if config.routing else config
    dispatcher, queue = setup(tmp_path)
    brief_comment = comment("brief-1", _brief_comment("full"), author="grok-login", created_at=1)
    go = comment("go-1", GO.format(state="planning"), author="grok-login", created_at=2)
    t = replace(ticket(brief_comment, go, factory_config=config), routing_snapshot=(central, table))
    dispatcher.process(t)

    plan_job = queue.claim("codex")
    assert plan_job is not None and plan_job.request.action == "plan"
