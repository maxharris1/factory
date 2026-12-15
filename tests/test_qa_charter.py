from __future__ import annotations

from dataclasses import replace

import pytest

from lib.evidence.scenarios import Scenario
from lib.qa_charter import CATALOG, MAX_PROBES, Budget, Capture, Intent, charter, contradictions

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


READ_ONLY_LISTS = [
    "list of viewer edits the admin approved",
    "read-only list of change requests from a viewer",
    "table of edits that change a viewer's role",
    "read-only feed of admins who update permissions",
    "browse the results the editor saves each day",
    "read only listing of change requests from a viewer",
    "read-only listing of change requests from a viewer",
]
MUTATING = {"list-change-while-scrolled"} | {probe.id for probe in CATALOG if probe.trait in {"save", "role"}}


@pytest.mark.parametrize("target", READ_ONLY_LISTS)
def test_a_read_only_list_never_selects_a_write_probe(target: str) -> None:
    intent = replace(
        LIST,
        target=target,
        consequences=frozenset({"unauthorized-access"}),
        fixtures=frozenset({"viewer-account", "long-list"}),
    )
    result = charter(intent, Budget(3))

    assert result.action == "unresolved"
    assert [probe.trait for probe in result.probes] == ["list", "list", "list"]
    assert not MUTATING & {probe.id for probe in result.probes}
    assert {probe.kind for probe in result.probes} == {"boundary", "recovery", "state-transition"}
    assert {probe.trait for probe in CATALOG if probe.id in dict(result.excluded)} <= {"list"}


@pytest.mark.parametrize("target", READ_ONLY_LISTS)
def test_the_caller_resolves_an_ambiguous_target(target: str) -> None:
    intent = replace(
        LIST,
        target=target,
        consequences=frozenset({"unauthorized-access"}),
        fixtures=frozenset({"viewer-account", "long-list"}),
    )

    read = charter(replace(intent, action="read"), Budget(MAX_PROBES))
    write = charter(replace(intent, action="write"), Budget(MAX_PROBES))

    assert read.action == "read"
    assert {probe.trait for probe in read.probes} == {"list"}
    assert write.action == "write"
    assert {probe.trait for probe in write.probes} - {"list"}


@pytest.mark.parametrize("action", ["read", None])
@pytest.mark.parametrize("intent", [LIST, *(replace(LIST, target=target) for target in READ_ONLY_LISTS)])
def test_only_a_write_action_selects_a_probe_that_mutates(intent: Intent, action: str | None) -> None:
    result = charter(replace(intent, action=action), Budget(MAX_PROBES))

    assert result.action != "write"
    assert not MUTATING & {probe.id for probe in result.probes}
    assert ("list-change-while-scrolled", "needs a write action") in result.excluded
    assert {probe.kind for probe in result.probes} == KINDS


def test_a_read_action_keeps_write_probes_out_of_an_unambiguous_write() -> None:
    result = charter(replace(SAVE, action="read"), Budget(MAX_PROBES))

    assert result.action == "read"
    assert result.probes == ()
    assert result.excluded == ()


@pytest.mark.parametrize(
    ("intent", "action", "probes", "excluded"),
    [
        (
            SAVE,
            None,
            ("save-retry-after-failure", "save-double-submit", "save-longest-value"),
            (("save-reload", "over budget"),),
        ),
        (
            replace(SAVE, fixtures=frozenset()),
            None,
            ("save-double-submit", "save-longest-value", "save-reload"),
            (("save-retry-after-failure", "needs fixture network-fault"),),
        ),
        (
            ROLE,
            None,
            ("role-below-minimum", "role-revoked-mid-edit", "role-refusal-keeps-input"),
            (("role-at-minimum", "over budget"),),
        ),
        (
            replace(LIST, target="edit a row in the long list of cases"),
            "write",
            ("list-last-item", "list-filter-clear", "list-change-while-scrolled"),
            (
                ("list-load-failure", "needs fixture network-fault"),
                ("list-page-edge", "over budget"),
                ("list-refresh-while-scrolled", "over budget"),
                ("list-empty", "over budget"),
            ),
        ),
    ],
)
def test_authorized_writes_and_long_lists_keep_their_probes_fixtures_and_budget(
    intent: Intent, action: str | None, probes: tuple[str, ...], excluded: tuple[tuple[str, str], ...]
) -> None:
    result = charter(replace(intent, action=action), Budget(3))

    assert tuple(probe.id for probe in result.probes) == probes
    assert result.excluded == excluded
    assert result.budget == Budget(3)
    assert all(probe.evidence for probe in result.probes)
    assert result.scenario == intent.scenario


SELECTION = Intent(
    scenario=Scenario(
        "qa-5", "ac-5", "In the dashboard-qa-run table, select scenario qa-2 and read its proof panel.",
        "the proof panel shows qa-2's criterion.", None, (),
    ),
    target="select a scenario row in the table and inspect its proof panel",
    consequences=frozenset({"stale-view"}),
    fixtures=frozenset(),
    environment="preview",
)


def test_selecting_a_row_with_linked_proof_gets_a_read_only_rapid_switch_probe() -> None:
    result = charter(SELECTION, Budget(MAX_PROBES))

    probe = next(probe for probe in result.probes if probe.trait == "selection")
    assert probe.id == "selection-rapid-switch"
    assert probe.ask == (
        "Select one row, then another before its detail loads; wait out the delayed response, then refresh."
    )
    assert probe.evidence == (
        "The old and new scenario ids, the selected row and the proof identity shown after each settles, "
        "with a screenshot as contradictory evidence wherever they diverge."
    )
    assert not probe.writes
    assert result.action == "read"
    assert result.scenario == SELECTION.scenario
    assert result.environment == SELECTION.environment


@pytest.mark.parametrize(
    "target",
    [
        "long list of cases",
        "select a page size for the plain table of cases",
        "the about page",
        "the proof panel for the release notes",
    ],
)
def test_a_target_without_a_selection_linked_to_a_detail_gets_no_selection_probe(target: str) -> None:
    result = charter(replace(SELECTION, target=target, fixtures=frozenset({"long-list"})), Budget(MAX_PROBES))

    considered = {probe.id for probe in result.probes} | {probe_id for probe_id, _ in result.excluded}
    assert "selection-rapid-switch" not in considered


def test_an_exhausted_budget_cuts_the_selection_probe() -> None:
    intent = replace(SELECTION, consequences=frozenset({"hidden-content"}), fixtures=frozenset({"long-list"}))

    result = charter(intent, Budget(1))

    assert [probe.id for probe in result.probes] == ["list-last-item"]
    assert ("selection-rapid-switch", "over budget") in result.excluded


def test_switching_selection_after_a_write_wording_stays_read_only() -> None:
    result = charter(replace(SELECTION, target="select the row that changes the evidence panel"), Budget(MAX_PROBES))

    assert result.action == "read"
    assert [probe.id for probe in result.probes] == ["selection-rapid-switch"]


STABLE = (
    Capture(previous="qa-1", requested="qa-2", selected="qa-2", shown="qa-2"),
    Capture(previous="qa-2", requested="qa-3", selected="qa-3", shown="qa-3"),
)
STALE = (
    Capture(previous="qa-1", requested="qa-2", selected="qa-2", shown="qa-2"),
    Capture(previous="qa-2", requested="qa-3", selected="qa-3", shown="qa-2"),
    Capture(previous="qa-3", requested="qa-4", selected="qa-3", shown="qa-3"),
)


def test_a_stable_matching_sequence_has_no_contradiction() -> None:
    assert contradictions(STABLE) == ()


def test_a_stale_response_sequence_names_each_capture_that_diverges() -> None:
    assert contradictions(STALE) == STALE[1:]
