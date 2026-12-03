from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from lib.brief import render_brief
from lib.dispatch.plan import plan_mode_of, plan_slot_for
from lib.dispatcher import TrackedTicket
from lib.factory_md import load_factory_md
from lib.queue import Job
from lib.role_router import central_routing, resolve_slot, routing_argv_for_detail
from tests.test_brief import FACTORY_ROOT
from tests.test_dispatcher import ANSWERS, GO, PLAN, VERDICT, comment, setup, ticket
from tests.test_plan_size import SizeFlow, estimated
from tests.test_resume_plan import ResumeFlow
from tests.test_rounds_and_caps import HEADS, round_of

FLAG = (
    "Size flag: the PR changes {changed_lines} lines, over both the plan's estimate of {estimate} x1.35 "
    "({padded}) and the 400-line plan line. It is not a finding and does not block. Use the estimate in "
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


def planned_review(tmp_path: Path, estimate: int, changed_lines: int | None) -> tuple[Sized, Job]:
    flow = Sized(tmp_path)
    assert flow.plan("500", "ac=met", estimated(estimate)) == "queued-plan-build"
    return flow, review(flow, changed_lines)


def size_flag(job: Job) -> dict | None:
    return json.loads(job.request.detail or "{}").get("size_flag")


def brief(job: Job) -> str:
    return render_brief(job, bot="codex-bot", factory_root=FACTORY_ROOT, context=None)


def test_a_ready_far_over_its_estimate_carries_the_flag_into_the_review_brief(tmp_path: Path) -> None:
    _flow, job = planned_review(tmp_path, 290, 401)

    assert size_flag(job) == {"changed_lines": 401, "estimate": 290}
    assert brief(job).count(FLAG.format(changed_lines=401, estimate=290, padded=392)) == 1


@pytest.mark.parametrize(("estimate", "changed_lines"), [(290, 400), (100, 390), (290, None)])
def test_a_ready_within_the_line_or_of_unknown_size_has_no_flag(
    tmp_path: Path, estimate: int, changed_lines: int | None
) -> None:
    _flow, job = planned_review(tmp_path, estimate, changed_lines)

    assert size_flag(job) is None
    assert "Size flag:" not in brief(job)


@pytest.mark.parametrize(("changed_lines", "flag"), [(540, None), (541, {"changed_lines": 541, "estimate": 400})])
def test_a_plan_parked_for_size_and_resumed_is_judged_on_its_padded_estimate(
    tmp_path: Path, changed_lines: int, flag: dict | None
) -> None:
    flow = Sized(tmp_path)
    assert flow.plan("500", "ac=met", estimated(400)) == "waiting-max-size"
    assert flow.say("501", ANSWERS, "grok-login") == "resumed-build"

    assert size_flag(review(flow, changed_lines)) == flag


def test_a_ticket_built_without_a_plan_has_no_flag(tmp_path: Path) -> None:
    flow = Lines(tmp_path, enabled=True)
    assert flow.say("1", GO.format(state="building"), "grok-login") == "queued-build"

    assert size_flag(review(flow, 900)) is None


@pytest.mark.parametrize("changed_lines", [400, 401])
def test_the_flag_does_not_change_how_an_approve_is_handled(tmp_path: Path, changed_lines: int) -> None:
    flow, job = planned_review(tmp_path, 290, changed_lines)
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
