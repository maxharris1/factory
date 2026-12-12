from dataclasses import asdict, astuple, replace

import pytest

from lib.dispatch.types import RouteError
from lib.factory_md import FactoryRouting
from lib.role_router import Candidate, RoutingConfig
from tests.test_dispatcher import comment, factory, ticket
from tests.test_routing_review_off import ROUTED, _enqueue_review, _go, _jobs, _rig, _save_settings

BUILD = Candidate("claude", "claude-opus-5-5", "medium")
REVIEW = Candidate("codex", "gpt-6.2-sol", "high")
NEW_BUILD = Candidate("claude", "claude-sonnet-4", "high")
NEW_REVIEW = Candidate("codex", "gpt-6.2-astra", "xhigh")


def _pools(builder, *reviewers):
    return {
        "shares": None,
        "pools": {"build": [asdict(builder)], "review": [asdict(r) for r in reviewers]},
    }


def _after_change(tmp_path, monkeypatch, *, pin="", factory=ROUTED, reviewer=NEW_REVIEW):
    dispatcher, queue, _, config = _rig(tmp_path, monkeypatch)
    version = _save_settings(queue, config, _pools(BUILD, REVIEW))
    go = comment("go-1", _go(pin), author="grok-login")
    tracked = ticket(go, factory_config=factory)
    dispatcher.process(tracked)
    assert [job.request.action for job in _jobs(queue)] == ["build"]
    stored = dispatcher._routed(tracked).router_picks
    assert (stored.builder, stored.reviewer) == (BUILD, REVIEW)

    _save_settings(queue, config, _pools(NEW_BUILD, reviewer), now=101, expect=version)
    return dispatcher._routed(tracked)


def test_routed_takes_the_reverted_reviewer_model(tmp_path, monkeypatch):
    routed = _after_change(tmp_path, monkeypatch)
    assert routed.router_picks.reviewer == NEW_REVIEW
    assert routed.factory.reviewer_model == NEW_REVIEW.model


def test_routed_takes_the_reverted_builder_model(tmp_path, monkeypatch):
    routed = _after_change(tmp_path, monkeypatch)
    assert routed.router_picks.builder == NEW_BUILD
    assert routed.factory.builder_model == NEW_BUILD.model


def test_routed_refreshes_effort_alone(tmp_path, monkeypatch):
    changed = replace(REVIEW, effort="medium")
    routed = _after_change(tmp_path, monkeypatch, reviewer=changed)
    assert routed.router_picks.reviewer == changed


def test_named_go_reviewer_pin_keeps_its_model(tmp_path, monkeypatch):
    routed = _after_change(tmp_path, monkeypatch, pin="reviewer=codex ")
    assert routed.router_picks.reviewer == REVIEW
    assert routed.router_picks.builder == NEW_BUILD


def test_named_go_builder_pin_keeps_its_model(tmp_path, monkeypatch):
    routed = _after_change(tmp_path, monkeypatch, pin="builder=claude ")
    assert routed.router_picks.builder == BUILD
    assert routed.router_picks.reviewer == NEW_REVIEW


def test_factory_md_review_slot_pin_keeps_its_model(tmp_path, monkeypatch):
    slots = {"review": (astuple(REVIEW),)}
    factory = replace(ROUTED, routing=FactoryRouting(slots=slots))
    routed = _after_change(tmp_path, monkeypatch, factory=factory)
    assert routed.router_picks.reviewer == REVIEW


@pytest.mark.parametrize(
    "effort, expected",
    [("high", REVIEW), ("medium", replace(NEW_REVIEW, effort="high"))],
    ids=["keep-second-model", "refresh-to-first-matching-harness"],
)
def test_multi_model_pool_compares_routed_efforts(tmp_path, monkeypatch, effort, expected):
    dispatcher, queue, _, config = _rig(tmp_path, monkeypatch)
    pool = (BUILD, NEW_REVIEW, replace(REVIEW, effort="max"))
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: replace(config, roles={"review": pool}))
    route = {
        "builder": BUILD.harness,
        "builder_model": BUILD.model,
        "reviewer": REVIEW.harness,
        "reviewer_model": REVIEW.model,
        "reviewer_effort": effort,
    }
    _enqueue_review(queue, recipient="codex", routing=route)

    routed = dispatcher._routed(ticket(factory_config=ROUTED))
    assert routed.router_picks.reviewer == expected


def test_reviewer_refresh_into_builder_family_triggers_repick(tmp_path, monkeypatch):
    dispatcher, queue, _, config = _rig(tmp_path, monkeypatch)
    original = Candidate("cursor", "grok-4.7-xhigh", "high")
    version = _save_settings(queue, config, _pools(BUILD, original))
    _enqueue_review(queue, recipient="cursor")

    changed = replace(BUILD, harness="cursor")
    _save_settings(queue, config, _pools(BUILD, changed, REVIEW), now=101, expect=version)
    routed = dispatcher._routed(ticket(factory_config=ROUTED))
    assert routed.router_picks.reviewer == REVIEW


def test_refresh_excludes_both_actual_and_prospective_builder_families(tmp_path, monkeypatch):
    dispatcher, queue, _, config = _rig(tmp_path, monkeypatch)
    original = replace(BUILD, harness="cursor")
    changed = replace(REVIEW, harness="cursor")
    version = _save_settings(queue, config, _pools(original, REVIEW))
    tracked = ticket(comment("go-1", _go(), author="grok-login"), factory_config=ROUTED)
    dispatcher.process(tracked)
    build = queue.claim("cursor")
    queue.finish(build.id, owner="cursor", handoff_comment_id="ready-1")

    third = Candidate("gemini", "gemini-4-neon", "high")
    version = _save_settings(queue, config, _pools(changed, REVIEW, BUILD, third), now=101, expect=version)
    routed = dispatcher._routed(tracked)
    assert routed.router_picks.builder == changed
    assert routed.router_picks.reviewer == third

    _save_settings(queue, config, _pools(changed, REVIEW, BUILD), now=102, expect=version)
    with pytest.raises(RouteError, match="same-family"):
        dispatcher._routed(tracked)


def test_outside_queue_builder_keeps_its_family_for_review(tmp_path, monkeypatch):
    dispatcher, queue, _, _ = _rig(tmp_path, monkeypatch)
    build_pool = (Candidate("cursor", "gpt-6.2-astra", "high"),)
    roles = {
        role: build_pool for role in ("build", "build:feature", "plan", "plan:light")
    } | {"review": (REVIEW, Candidate("cursor", "grok-4.7-xhigh", "high"))}
    monkeypatch.setattr("lib.dispatch.helpers.central_routing", lambda: RoutingConfig("medium", roles))
    route = {
        "builder": "cursor",
        "builder_model": "grok-4.7-xhigh",
        "reviewer": REVIEW.harness,
        "reviewer_model": REVIEW.model,
    }
    _enqueue_review(queue, recipient="codex", builder="cursor", routing=route)

    routed = dispatcher._routed(ticket(factory_config=ROUTED))
    assert routed.router_picks.builder.model == "grok-4.7-xhigh"
    assert routed.router_picks.reviewer == REVIEW


def test_no_routing_repo_without_live_mix_keeps_stored_models(tmp_path, monkeypatch):
    dispatcher, queue, _, _ = _rig(tmp_path, monkeypatch)
    route = {
        "builder": BUILD.harness,
        "builder_model": BUILD.model,
        "reviewer": REVIEW.harness,
        "reviewer_model": "gpt-5-legacy",
    }
    _enqueue_review(queue, recipient="codex", routing=route)

    routed = dispatcher._routed(ticket(factory_config=factory()))
    assert routed.router_picks.reviewer == Candidate("codex", "gpt-5-legacy", None)
    assert routed.factory.reviewer_model == "gpt-5-legacy"
    assert routed.router_picks.builder.effort is None


def test_no_routing_repo_with_live_mix_still_refreshes(tmp_path, monkeypatch):
    routed = _after_change(tmp_path, monkeypatch, factory=factory())
    assert (routed.router_picks.builder, routed.router_picks.reviewer) == (NEW_BUILD, NEW_REVIEW)
