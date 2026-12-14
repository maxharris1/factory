from __future__ import annotations

from dataclasses import replace

import pytest

from lib.evidence.scenarios import Scenario
from lib.qa_charter import CATALOG, MAX_PROBES, Budget, Intent, charter

SAVE = Intent(
    scenario=Scenario("qa-1", "ac-1", "Edit the case title and save.", 'the title reads "Renamed".', None, ()),
    target="retryable save of the case title",
    consequences=frozenset({"duplicate-write", "data-loss"}),
    fixtures=frozenset({"network-fault"}),
    environment="staging",
)
LIST = Intent(
    scenario=Scenario("qa-2", "ac-2", "Open the cases page.", "every case in pack big-01 is listed.", "big-01", ()),
    target="long list of cases",
    consequences=frozenset({"hidden-content"}),
    fixtures=frozenset({"long-list", "empty-list"}),
    environment="preview",
)
ROLE = Intent(
    scenario=Scenario("qa-3", "ac-3", "As an editor, rename the project.", "the new name shows.", None, ()),
    target="role-sensitive edit of the project name",
    consequences=frozenset({"unauthorized-access"}),
    fixtures=frozenset({"viewer-account"}),
    environment="staging",
)
KINDS = {"boundary", "recovery", "state-transition"}


@pytest.mark.parametrize(("intent", "trait"), [(SAVE, "save"), (LIST, "list"), (ROLE, "role")])
def test_each_intent_gets_a_small_prioritized_mix_of_relevant_probes_with_evidence(intent: Intent, trait: str) -> None:
    result = charter(intent, Budget(3))

    assert 0 < len(result.probes) <= 3
    assert {probe.kind for probe in result.probes} == KINDS
    assert all(probe.trait == trait for probe in result.probes)
    assert all(probe.evidence for probe in result.probes)


def test_probes_guarding_declared_consequences_come_first() -> None:
    probes = charter(SAVE, Budget(MAX_PROBES)).probes

    assert probes[0].id == "save-retry-after-failure"
    assert probes[0].guards == SAVE.consequences


def test_unrelated_probes_are_excluded() -> None:
    for intent, trait in [(SAVE, "save"), (LIST, "list"), (ROLE, "role")]:
        result = charter(intent, Budget(MAX_PROBES))
        others = {probe.id for probe in CATALOG if probe.trait != trait}
        assert not others & {probe.id for probe in result.probes}
        assert not others & {probe_id for probe_id, _ in result.excluded}


def test_a_target_with_no_known_risk_gets_no_probes() -> None:
    result = charter(replace(SAVE, target="the about page"), Budget(3))

    assert result.probes == ()
    assert result.excluded == ()


def test_probes_needing_a_missing_fixture_are_excluded_with_the_reason() -> None:
    result = charter(replace(SAVE, fixtures=frozenset()), Budget(MAX_PROBES))

    assert "save-retry-after-failure" not in {probe.id for probe in result.probes}
    assert ("save-retry-after-failure", "needs fixture network-fault") in result.excluded


def test_the_budget_is_recorded_and_cuts_the_lowest_priority_probes() -> None:
    full = charter(SAVE, Budget(MAX_PROBES))
    small = charter(SAVE, Budget(1))

    assert small.budget == Budget(1)
    assert small.probes == full.probes[:1]
    over = {probe_id for probe_id, reason in small.excluded if reason == "over budget"}
    assert {probe.id for probe in full.probes[1:]} <= over


def test_the_same_intent_and_budget_give_the_same_charter() -> None:
    assert charter(LIST, Budget(2)) == charter(replace(LIST), Budget(2))


@pytest.mark.parametrize("size", [0, MAX_PROBES + 1])
def test_a_budget_outside_the_cap_is_refused(size: int) -> None:
    with pytest.raises(ValueError, match="probes"):
        Budget(size)


@pytest.mark.parametrize("intent", [SAVE, LIST, ROLE])
def test_no_budget_changes_the_scenario_or_the_environment(intent: Intent) -> None:
    for size in range(1, MAX_PROBES + 1):
        result = charter(intent, Budget(size))
        assert result.scenario == intent.scenario
        assert (result.scenario.id, result.scenario.passes) == (intent.scenario.id, intent.scenario.passes)
        assert result.environment == intent.environment


@pytest.mark.parametrize(
    ("target", "fixtures", "traits"),
    [
        ("retry loading a long list of cases", frozenset({"long-list", "network-fault"}), {"list"}),
        ("read-only PDF viewer", frozenset(), set()),
        ("viewer for the case history", frozenset({"viewer-account"}), set()),
        ("retry the dashboard refresh", frozenset({"network-fault"}), set()),
        ("rename the project as an editor", frozenset({"viewer-account"}), {"role"}),
        ("save the project name as an editor", frozenset({"viewer-account"}), {"save", "role"}),
        ("open the long list of saved searches", frozenset({"long-list", "network-fault"}), {"list"}),
        ("list of recent changes as an admin", frozenset({"long-list", "viewer-account"}), {"list"}),
        ("table of past edits and updates for a viewer", frozenset({"long-list", "viewer-account"}), {"list"}),
        ("feed of game saves", frozenset({"long-list", "network-fault"}), {"list"}),
        ("user saves the case title and retries on failure", frozenset({"network-fault"}), {"save"}),
        ("the editor edits the project name", frozenset({"viewer-account"}), {"role"}),
        ("an admin renames a project", frozenset({"viewer-account"}), {"role"}),
        ("the viewer submits the form", frozenset({"network-fault", "viewer-account"}), {"save", "role"}),
        ("table of viewer edits", frozenset({"long-list", "viewer-account"}), {"list"}),
        ("list of recent changes the admin made", frozenset({"long-list", "viewer-account"}), {"list"}),
        ("game saves the editor kept", frozenset({"viewer-account", "network-fault"}), set()),
    ],
)
def test_write_and_role_probes_need_a_write_action_in_the_target(
    target: str, fixtures: frozenset[str], traits: set[str]
) -> None:
    intent = replace(LIST, target=target, consequences=frozenset({"stale-view", "hidden-content"}), fixtures=fixtures)
    result = charter(intent, Budget(MAX_PROBES))

    considered = {probe.id for probe in result.probes} | {probe_id for probe_id, _ in result.excluded}
    assert {probe.trait for probe in CATALOG if probe.id in considered} == traits


def test_a_read_only_list_of_saved_items_gets_only_list_probes() -> None:
    intent = replace(
        LIST,
        scenario=Scenario("qa-4", "ac-2", "Open Saved Searches and scroll to the last one.", "the last search shows.", None, ()),
        target="open the long list of saved searches",
        consequences=frozenset({"stale-view"}),
        fixtures=frozenset({"long-list", "network-fault"}),
    )
    result = charter(intent, Budget(3))

    assert [probe.trait for probe in result.probes] == ["list", "list", "list"]


@pytest.mark.parametrize(
    ("target", "consequence", "fixture", "trait"),
    [
        ("user saves the case title and retries on failure", "duplicate-write", "network-fault", "save"),
        ("the editor edits the project name", "unauthorized-access", "viewer-account", "role"),
    ],
)
def test_a_third_person_write_gets_its_probes(target: str, consequence: str, fixture: str, trait: str) -> None:
    scenario = Scenario("qa-1", "ac-1", target, "One change persists.", None, ())
    intent = Intent(scenario, target, frozenset({consequence}), frozenset({fixture}), "preview")
    result = charter(intent, Budget(3))

    assert [probe.trait for probe in result.probes] == [trait, trait, trait]
