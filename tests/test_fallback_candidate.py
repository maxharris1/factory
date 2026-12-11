import json
from dataclasses import replace
from functools import partial

import pytest

from lib.dispatch.helpers import fallback_candidate, routing_after_failover
from lib.factory_md import FactoryRouting
from lib.role_router import Candidate, RoutingConfig
from lib.schema import routed_slot
from tests.test_dispatcher import factory


GEMINI = Candidate("gemini", "gemini-pro", "high")
CURSOR = Candidate("cursor", "grok-4", "medium")
pick = partial(
    fallback_candidate,
    action="build",
    recipient="codex",
    routing_enabled=True,
    ticket_type=None,
    plan_mode="full",
    builder=("claude", None),
    reviewer=("codex", None),
    refused=frozenset(),
    used=frozenset(),
    off_build=frozenset(),
    off_review=frozenset(),
    placeable=lambda harness: True,
    factory=None,
    central=RoutingConfig("medium", {"build": (GEMINI, CURSOR)}),
)


@pytest.mark.parametrize(
    "change",
    [
        {"routing_enabled": False},
        {"recipient": "grok"},
        {"action": "qa"},
        {"action": "plan:light"},
    ],
)
def test_ineligible_request(change):
    central = RoutingConfig("medium", {slot: (GEMINI,) for slot in ("build", "qa", "plan:light")})
    assert pick(central=central, **change) is None


@pytest.mark.parametrize(
    ("action", "ticket_type", "plan_mode", "slot"),
    [
        ("review", None, None, "review"),
        ("plan", None, "full", "plan"),
        ("plan", None, "light", "plan:light"),
        ("build", "feature", None, "build:feature"),
        ("build", None, None, "build"),
        ("fix", "bug-fix", None, "build:bug"),
        ("fix", None, None, "build"),
    ],
)
def test_slot_and_opposing_family(action, ticket_type, plan_mode, slot):
    roles = {}
    for name in ("review", "plan", "plan:light", "build:feature", "build:bug", "build"):
        excluded = Candidate("claude") if name == "review" else Candidate("codex")
        roles[name] = (excluded, Candidate("gemini", f"gemini-{name.replace(':', '-')}"))
    assert pick(
        action=action,
        ticket_type=ticket_type,
        plan_mode=plan_mode,
        central=RoutingConfig("medium", roles),
    ) == roles[slot][1]


@pytest.mark.parametrize(("action", "side"), [("review", "builder"), ("build", "reviewer")])
@pytest.mark.parametrize("unknown", [None, ("cursor", None)])
def test_unresolved_opposing_family(action, side, unknown):
    assert pick(
        action=action,
        central=RoutingConfig("medium", {action: (GEMINI,)}),
        **{side: unknown},
    ) is None


def test_cursor_builder_excludes_its_model_family_even_with_no_stored_reviewer():
    assert pick(
        action="review",
        builder=("cursor", "gemini-pro"),
        reviewer=None,
        central=RoutingConfig("medium", {"review": (GEMINI, CURSOR)}),
    ) == CURSOR


def test_stored_contradiction_excludes_the_harness_family():
    openai = Candidate("codex", "gpt-5")
    pool = (Candidate("cursor", "claude-opus"), openai)
    assert pick(
        action="review",
        builder=("claude", "gpt-5"),
        central=RoutingConfig("medium", {"review": pool}),
    ) == openai


@pytest.mark.parametrize(
    ("rejected", "change"),
    [
        (GEMINI, {"refused": {"gemini"}}),
        (GEMINI, {"used": {"gemini"}}),
        (GEMINI, {"placeable": lambda harness: harness != "gemini"}),
        (Candidate("cursor"), {}),
        (Candidate("gemini", "claude-opus"), {}),
        (Candidate("cursor", "gpt-5"), {}),
    ],
)
def test_skips_ineligible_candidate(rejected, change):
    central = RoutingConfig("medium", {"build": (rejected, CURSOR)})
    assert pick(central=central, **change) == CURSOR


@pytest.mark.parametrize("pool", [(), (Candidate("codex"), Candidate("cursor"))])
def test_no_survivors(pool):
    assert pick(central=RoutingConfig("medium", {"build": pool})) is None


def test_recipient_is_eligible_until_used():
    assert pick(recipient="gemini") == GEMINI
    assert pick(recipient="gemini", used={"gemini"}) == CURSOR


@pytest.mark.parametrize(
    ("action", "ticket_type", "mode", "slot", "build_off_pick", "review_off_pick"),
    [
        ("review", None, None, "review", GEMINI, CURSOR),
        ("build", None, None, "build", CURSOR, GEMINI),
        ("fix", "bug", None, "build:bug", CURSOR, GEMINI),
        ("plan", None, "full", "plan", GEMINI, GEMINI),
        ("plan", None, "light", "plan:light", GEMINI, GEMINI),
    ],
)
def test_central_off_sets(action, ticket_type, mode, slot, build_off_pick, review_off_pick):
    select = partial(
        pick,
        action=action,
        ticket_type=ticket_type,
        plan_mode=mode,
        central=RoutingConfig("medium", {slot: (GEMINI, CURSOR)}),
    )
    assert select(off_build={"gemini"}) == build_off_pick
    assert select(off_review={"gemini"}) == review_off_pick


@pytest.mark.parametrize(
    ("action", "legacy"),
    [("build", Candidate("claude", "claude-legacy")), ("review", Candidate("codex", "gpt-legacy"))],
)
def test_off_sets_ignore_factory_override_and_legacy_fallback(action, legacy):
    base = replace(factory(), builder_model="claude-legacy", reviewer_model="gpt-legacy")
    override = FactoryRouting(slots={action: (("gemini", "gemini-override", "high"),)})
    off = {"gemini", legacy.harness}
    select = partial(pick, action=action, off_build=off, off_review=off)
    # When central routing defines the slot, factory routing overrules factory.md slots.
    assert select(
        factory=replace(base, routing=override),
        central=RoutingConfig("medium", {action: (CURSOR,)}),
    ) == CURSOR
    # When central routing specifies inherit, factory.md slots act as fallback before legacy.
    assert select(
        factory=replace(base, routing=override),
        central=RoutingConfig("medium", {action: "inherit"}),
    ) == Candidate("gemini", "gemini-override", "high")
    assert select(factory=base, central=RoutingConfig("medium", {action: "inherit"})) == legacy


def test_preserves_list_order_model_and_effort_above_budget():
    preferred = Candidate("claude", "claude-opus", "max")
    for pool in ((preferred, GEMINI), (GEMINI, preferred)):
        assert pick(central=RoutingConfig("small", {"build": pool})) == pool[0]


def _stale_routing():
    return {
        "builder": "claude", "builder_model": "claude-opus", "builder_effort": "max",
        "reviewer": "codex", "reviewer_model": "gpt-5", "reviewer_effort": "high",
        "planner": "gemini", "plan_model": "gemini-pro", "plan_effort": "low",
    }


@pytest.mark.parametrize(
    ("action", "reviewer_harness", "expected_routing"),
    [
        ("review", "cursor", {
            "builder": "claude", "builder_model": "claude-opus", "builder_effort": "max",
            "reviewer": "cursor", "reviewer_model": "grok-4", "reviewer_effort": "medium",
            "planner": "gemini", "plan_model": "gemini-pro", "plan_effort": "low",
        }),
        ("plan", "codex", {
            "builder": "cursor", "builder_model": "grok-4", "builder_effort": "medium",
            "reviewer": "codex", "reviewer_model": "gpt-5", "reviewer_effort": "high",
            "planner": "cursor", "plan_model": "grok-4", "plan_effort": "medium",
        }),
        ("build", "codex", {
            "builder": "cursor", "builder_model": "grok-4", "builder_effort": "medium",
            "reviewer": "codex", "reviewer_model": "gpt-5", "reviewer_effort": "high",
            "planner": "gemini", "plan_model": "gemini-pro", "plan_effort": "low",
        }),
        ("fix", "codex", {
            "builder": "cursor", "builder_model": "grok-4", "builder_effort": "medium",
            "reviewer": "codex", "reviewer_model": "gpt-5", "reviewer_effort": "high",
            "planner": "gemini", "plan_model": "gemini-pro", "plan_effort": "low",
        }),
    ],
)
def test_routing_after_failover_preserves_detail(action, reviewer_harness, expected_routing):
    context = {
        "action": action, "head": "a" * 40, "round": "2/4", "pr_number": "123",
        "project_bot": "example", "brief": "brief text", "instruction": "fix instruction",
        "plan_mode": "light", "retry_of": "retry-id", "source": "comment:123",
        "ticket_type": "feature", "proof": [{"id": "ac-1", "kind": "review", "journeys": []}],
        "rebase": {"reviewed_base": "b" * 40},
        "extension": {"tags": ["keep"]},
    }
    sample = {"build": {"skipped": ["gemini"]}}
    routing_extension = {"next": ["keep"]}
    detail = {
        **context, "reviewer_harness": "codex", "failover_of": "earlier-id",
        "routing": {**_stale_routing(), "sample": sample, "extension": routing_extension},
    }
    original = json.dumps(detail, separators=(",", ":"), sort_keys=True)
    result = routing_after_failover(detail, action, CURSOR, "source-id")
    assert result == {
        **context, "reviewer_harness": reviewer_harness, "failover_of": "source-id",
        "routing": {**expected_routing, "sample": sample, "extension": routing_extension},
    }
    serialized = json.loads(json.dumps(result, separators=(",", ":"), sort_keys=True))
    assert serialized == result
    assert routed_slot(
        serialized["routing"], action=action, harness=CURSOR.harness, plan_mode="light",
    ) == ("grok-4", "medium")
    assert json.dumps(detail, separators=(",", ":"), sort_keys=True) == original
    result["routing"]["sample"]["build"]["skipped"].append("cursor")
    result["routing"]["extension"]["next"].append("new")
    result["extension"]["tags"].append("new")
    result["proof"][0]["journeys"].append("new")
    assert json.dumps(detail, separators=(",", ":"), sort_keys=True) == original


@pytest.mark.parametrize(
    ("action", "expected_harnesses", "model_keys", "effort_keys"),
    [
        ("review", {"reviewer": "cursor"}, ("reviewer_model",), ("reviewer_effort",)),
        ("plan", {"builder": "cursor", "planner": "cursor"},
         ("builder_model", "plan_model"), ("builder_effort", "plan_effort")),
        ("build", {"builder": "cursor"}, ("builder_model",), ("builder_effort",)),
        ("fix", {"builder": "cursor"}, ("builder_model",), ("builder_effort",)),
    ],
)
@pytest.mark.parametrize("model", [None, "grok-4"])
@pytest.mark.parametrize("effort", [None, "medium"])
def test_routing_after_failover_removes_unset_options(
    action, expected_harnesses, model_keys, effort_keys, model, effort,
):
    detail = {"routing": _stale_routing(), "reviewer_harness": "codex"}
    result = routing_after_failover(detail, action, Candidate("cursor", model, effort), "id")
    expected = {
        key: value for key, value in _stale_routing().items()
        if key not in model_keys + effort_keys
    }
    expected.update(expected_harnesses)
    if model is not None:
        expected.update(dict.fromkeys(model_keys, model))
    if effort is not None:
        expected.update(dict.fromkeys(effort_keys, effort))
    assert result == {
        "routing": expected, "failover_of": "id",
        "reviewer_harness": "cursor" if action == "review" else "codex",
    }
    assert detail == {"routing": _stale_routing(), "reviewer_harness": "codex"}
    assert routed_slot(result["routing"], action=action, harness="cursor") == (model, effort)


@pytest.mark.parametrize(
    ("action", "expected_minimal", "options"),
    [
        ("review", {"reviewer": "cursor"}, {"reviewer_model": "grok-4", "reviewer_effort": "medium"}),
        ("plan", {"builder": "cursor", "planner": "cursor"}, {
            "builder_model": "grok-4", "builder_effort": "medium",
            "plan_model": "grok-4", "plan_effort": "medium",
        }),
        ("build", {"builder": "cursor"}, {"builder_model": "grok-4", "builder_effort": "medium"}),
        ("fix", {"builder": "cursor"}, {"builder_model": "grok-4", "builder_effort": "medium"}),
    ],
)
@pytest.mark.parametrize("candidate", [Candidate("cursor"), CURSOR])
def test_routing_after_failover_creates_routing(action, expected_minimal, options, candidate):
    expected = {"failover_of": "id", "routing": {**expected_minimal}}
    if candidate == CURSOR:
        expected["routing"].update(options)
    if action == "review":
        expected["reviewer_harness"] = "cursor"
    assert routing_after_failover({}, action, candidate, "id") == expected


@pytest.mark.parametrize("has_routing", [False, True])
def test_routing_after_failover_other_action(has_routing):
    detail = {
        "reviewer_harness": "codex",
        "extension": {"tags": ["keep"]},
        "failover_of": "previous",
    }
    if has_routing:
        detail["routing"] = {**_stale_routing(), "sample": {"build": {"skipped": ["gemini"]}}}
    original = json.dumps(detail, separators=(",", ":"), sort_keys=True)
    result = routing_after_failover(detail, "qa", CURSOR, "id")
    assert result == {**detail, "failover_of": "id"}
    if has_routing:
        result["routing"]["sample"]["build"]["skipped"].append("cursor")
    result["extension"]["tags"].append("new")
    assert json.dumps(detail, separators=(",", ":"), sort_keys=True) == original
