import json
from dataclasses import asdict, astuple, replace

import pytest

from lib.factory_md import FactoryRouting
from tests.test_dispatcher import CIResult, GO, VERDICT, comment, queued_harness_jobs, ticket, ticket_row
from tests.test_live_model_refresh import BUILD, NEW_BUILD, NEW_REVIEW, REVIEW, _pools
from tests.test_routing_review_off import HEAD, ROUTED, _go, _ready, _retry_comment, _rig, _save_settings
from tests.test_routing_sampling import _pair_mix


def _fail_twice(dispatcher, queue, action, recipient):
    for attempt in (1, 2):
        job = queue.claim(recipient)
        assert (job.request.action, job.request.attempt) == (action, attempt)
        queue.finish(job.id, owner=recipient, handoff_comment_id=None)
        dispatcher.reconcile_jobs()
    row = ticket_row(queue)
    assert (row["stuck"], row["stuck_reason"]) == (1, "job-failed-2")
    return job


def _retry(tmp_path, monkeypatch, action, settings, *, pin="", factory=ROUTED):
    dispatcher, queue, _, config = _rig(tmp_path, monkeypatch)
    initial = _pools(BUILD, REVIEW)
    initial["pools"]["plan"] = [asdict(BUILD)]
    version = _save_settings(queue, config, initial)
    go = GO.format(state="planning") if action == "plan" else _go(pin)
    tracked = ticket(comment("go-1", go, author="grok-login"), factory_config=factory)
    dispatcher.process(tracked)
    if action in ("review", "fix"):
        build = queue.claim("claude")
        queue.finish(build.id, owner="claude", handoff_comment_id="ready-1")
        ready = comment("ready-1", _ready("claude"), author="claude-login", created_at=2)
        tracked = ticket(*tracked.comments, ready, head=HEAD, ci={HEAD: CIResult("success")}, factory_config=factory)
        dispatcher.process(tracked)
    if action == "fix":
        review = queue.claim("codex")
        queue.finish(review.id, owner="codex", handoff_comment_id="revise-1")
        verdict = VERDICT.format(round=1, head=HEAD, verdict="REVISE", risk="high")
        revise = comment("revise-1", verdict, author="codex-login", created_at=3)
        tracked = replace(tracked, comments=(*tracked.comments, revise))
        dispatcher.process(tracked)

    recipient = "codex" if action == "review" else "claude"
    failed = _fail_twice(dispatcher, queue, action, recipient)
    _save_settings(queue, config, settings, now=101, expect=version)
    retry = comment("retry-1", _retry_comment(), author="grok-login", created_at=4)
    dispatcher.process(replace(tracked, comments=(*tracked.comments, retry)))

    [replay] = queued_harness_jobs(queue)
    request = replay.request
    assert (request.action, request.recipient, request.head) == (action, recipient, failed.request.head)
    detail = json.loads(request.detail)
    assert detail["retry_of"] == failed.id
    assert detail["resume"] is True
    assert not any(
        c.startswith("harness-changed:") for c in detail["retry_context"]["changed_conditions"]
    )
    return json.loads(failed.request.detail)["routing"], detail["routing"]


@pytest.mark.parametrize(
    "builder, reviewer",
    [(NEW_BUILD, NEW_REVIEW), (BUILD, replace(REVIEW, effort="medium"))],
    ids=["model", "effort-only"],
)
def test_retry_codex_review_uses_live_slot(tmp_path, monkeypatch, builder, reviewer):
    old, new = _retry(tmp_path, monkeypatch, "review", _pools(builder, reviewer))
    assert (old["reviewer_model"], old["reviewer_effort"]) == (REVIEW.model, REVIEW.effort)
    assert (new["reviewer_model"], new["reviewer_effort"]) == (reviewer.model, reviewer.effort)
    assert new["builder_model"] == builder.model


@pytest.mark.parametrize("action", ["build", "fix"])
def test_retry_uses_live_builder(tmp_path, monkeypatch, action):
    old, new = _retry(tmp_path, monkeypatch, action, _pools(NEW_BUILD, REVIEW))
    assert old["builder_model"] == BUILD.model
    assert (new["builder_model"], new["builder_effort"]) == (NEW_BUILD.model, NEW_BUILD.effort)


def test_retry_plan_uses_live_planner(tmp_path, monkeypatch):
    settings = _pools(BUILD, REVIEW)
    settings["pools"]["plan"] = [asdict(NEW_BUILD)]
    old, new = _retry(tmp_path, monkeypatch, "plan", settings)
    assert old["plan_model"] == BUILD.model
    assert (new["plan_model"], new["plan_effort"]) == (NEW_BUILD.model, NEW_BUILD.effort)
    assert new["builder_model"] == BUILD.model


def test_retry_keeps_build_routing_when_live_builder_is_on_another_harness(tmp_path, monkeypatch):
    settings = _pair_mix(("gemini", "gemini-4-neon", "high"), astuple(REVIEW))
    old, new = _retry(tmp_path, monkeypatch, "build", settings)
    assert old["builder_model"] == BUILD.model
    assert new == old


@pytest.mark.parametrize(
    "action, pin, factory",
    [
        ("build", "builder=claude ", ROUTED),
        ("review", "reviewer=codex ", ROUTED),
        ("review", "", replace(ROUTED, routing=FactoryRouting(slots={"review": (astuple(REVIEW),)}))),
    ],
    ids=["named_go-builder", "named_go-reviewer", "factory-md-review"],
)
def test_retry_keeps_pinned_routing(tmp_path, monkeypatch, action, pin, factory):
    old, new = _retry(tmp_path, monkeypatch, action, _pools(NEW_BUILD, NEW_REVIEW), pin=pin, factory=factory)
    assert old["builder_model"] == BUILD.model
    assert old["reviewer_model"] == REVIEW.model
    assert new == old
