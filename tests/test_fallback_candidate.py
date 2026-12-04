from dataclasses import replace
from functools import partial

import pytest

from lib.dispatch.helpers import fallback_candidate
from lib.factory_md import FactoryRouting
from lib.role_router import Candidate, RoutingConfig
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
    assert select(
        factory=replace(base, routing=override),
        central=RoutingConfig("medium", {action: (CURSOR,)}),
    ) == Candidate("gemini", "gemini-override", "high")
    assert select(factory=base, central=RoutingConfig("medium", {action: "inherit"})) == legacy


def test_preserves_list_order_model_and_effort_above_budget():
    preferred = Candidate("claude", "claude-opus", "max")
    for pool in ((preferred, GEMINI), (GEMINI, preferred)):
        assert pick(central=RoutingConfig("small", {"build": pool})) == pool[0]
