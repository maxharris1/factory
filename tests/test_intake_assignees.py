from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from functools import partial
from pathlib import Path
from urllib.parse import quote

import pytest

from lib.config_overlay import overlay_keys, overlay_path
from lib.dispatcher import TicketRef
from lib.feeder.gates import assignee_allowed
from lib.intake_live import (
    LINEAR_ASSIGNED_INTAKE_QUERY,
    LINEAR_INTAKE_MAX_PAGES,
    LINEAR_INTAKE_QUERY,
    LINEAR_RELATIONS_QUERY,
    GitHubAdapterError,
    GitHubIntakeClient,
    LinearIntakeClient,
)
from lib.orch_yml import Intake, Project, load_orch_yml
from tests.test_config_overlay import ROOT, overlay_on, shipped  # noqa: F401
from tests.test_feeder import (
    GITHUB_ORCH,
    LINEAR_FACTORY_MD,
    FakeLinear,
    issue,
    linear_issue,
    make_feeder,
    rows,
)
from tests.test_feeder_template import flags, wakes
from tests.test_github_actions import RecordedGh
from tests.test_intake_live import FakeLinearSource, PagedLinearSource, events, linear_node, ok

OURS = "11111111-1111-4111-8111-111111111111"
ALSO_OURS = "22222222-2222-4222-8222-222222222222"
THEIRS = "33333333-3333-4333-8333-333333333333"

TWO_PROJECTS = """
poll_seconds: 60
linear:
  api_key_env: LINEAR_API_KEY
grok:
  webhook_url_env: FACTORY_WEBHOOK_URL
  webhook_key_env: FACTORY_WEBHOOK_KEY
trusted_logins:
  maxharris1: [grok-bot, claude-bot, codex-bot]
trusted_linear_users:
  max-linear-id: [grok-bot]
projects:
  - repo: acme/linear-app
    factory_ref: dev
    linear_project_ids: [proj-1, proj-2]
    intake:
      linear_state: In Progress
{assignees}"""

ALLOWLIST = f"      linear_assignees:\n        proj-1: [{OURS}, {ALSO_OURS}]\n"
ALLOWLISTED = TWO_PROJECTS.replace("{assignees}", ALLOWLIST)


def load(tmp_path: Path, assignees: str):
    path = tmp_path / "orch.yml"
    path.write_text(TWO_PROJECTS.replace("{assignees}", assignees), encoding="utf-8")
    return load_orch_yml(path, allow_placeholders=True)


def errors(findings) -> list[str]:
    return [item.message for item in findings if item.severity == "error"]


def in_project(identifier: str, project: str, assignee: str | None, **kwargs):
    return replace(linear_issue(identifier, **kwargs), linear_project=project, assignee=assignee)


def feeder_for(tmp_path: Path, *issues, orch: str = ALLOWLISTED):
    linear = FakeLinear()
    linear.issues = list(issues)
    feeder, _, github, _ = make_feeder(
        tmp_path, orch=orch, linear=linear, factory_text=LINEAR_FACTORY_MD
    )
    return feeder, github, linear


def fed(report) -> list[str]:
    return [ref.ticket_id for ref in report.fed]


def test_the_allowlist_is_a_mapping_of_project_id_to_user_ids(tmp_path: Path) -> None:
    config, findings = load(tmp_path, ALLOWLIST)

    assert errors(findings) == []
    assert config is not None
    intake = config.projects[0].intake
    assert dict(intake.linear_assignees) == {"proj-1": frozenset({OURS, ALSO_OURS})}


def test_no_allowlist_is_an_empty_mapping(tmp_path: Path) -> None:
    config, findings = load(tmp_path, "")

    assert errors(findings) == []
    assert dict(config.projects[0].intake.linear_assignees) == {}


@pytest.mark.parametrize(
    ("assignees", "message"),
    [
        ("      linear_assignees:\n        proj-1: []\n",
         "linear_assignees.proj-1 must be a non-empty list of Linear user ids"),
        ("      linear_assignees:\n        proj-1: [Max Harris]\n",
         "linear_assignees.proj-1 must be a non-empty list of Linear user ids"),
        ("      linear_assignees: {}\n", "linear_assignees must be a non-empty mapping"),
        (f"      linear_assignees:\n        proj-9: [{OURS}]\n",
         "linear_assignees names a project this entry does not watch"),
        (f"      linear_assignee:\n        proj-1: [{OURS}]\n",
         "unknown field 'projects[0].intake.linear_assignee'"),
    ],
    ids=["empty-list", "display-name", "empty-mapping", "unwatched-project", "unknown-field"],
)
def test_a_bad_allowlist_is_a_config_error(tmp_path: Path, assignees: str, message: str) -> None:
    config, findings = load(tmp_path, assignees)

    assert config is None
    assert any(message in item for item in errors(findings)), findings


def test_a_github_project_cannot_set_an_allowlist(tmp_path: Path) -> None:
    path = tmp_path / "orch.yml"
    path.write_text(
        "poll_seconds: 60\ntrusted_logins:\n  maxharris1: [grok-bot]\nprojects:\n"
        "  - repo: acme/app\n    intake:\n      label: factory:ready\n"
        f"      linear_assignees:\n        proj-1: [{OURS}]\n",
        encoding="utf-8",
    )
    config, findings = load_orch_yml(path, allow_placeholders=True)

    assert config is None
    assert any("linear_assignees needs linear_project_id" in item for item in errors(findings))


def test_overlay_keys_name_the_allowlist_without_ids() -> None:
    keys = overlay_keys({"projects": [{"repo": "a/b", "intake": {
        "linear_state": "In Progress",
        "linear_assignees": {"secret-project": [OURS]},
    }}]})

    assert keys == ["projects[a/b].intake.linear_state", "projects[a/b].intake.linear_assignees"]


def test_check_config_names_the_allowlist_overlay_and_prints_no_ids(
    overlay_on: None, shipped: tuple[Path, Path]  # noqa: F811
) -> None:
    orch, machines = shipped
    overlay_path(orch).write_text(
        "projects:\n  - repo: aut0-code/aut0\n"
        "    linear_project_id: secret-project-b\n"
        f"    intake:\n      linear_assignees:\n        secret-project-b: [{OURS}]\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(ROOT / "bin" / "orch"), "check-config",
         "--orch", str(orch), "--machines", str(machines), "--allow-placeholders"],
        capture_output=True, text=True, check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == (
        "overlay orch.local.yml sets: projects[aut0-code/aut0].linear_project_id, "
        "projects[aut0-code/aut0].intake.linear_assignees"
    )
    output = result.stdout + result.stderr
    assert "secret-project" not in output and OURS not in output


def test_an_issue_assigned_outside_the_allowlist_is_invisible(tmp_path: Path) -> None:
    broken = replace(in_project("AUT-8", "proj-1", THEIRS), body="No template at all.")
    feeder, github, _ = feeder_for(tmp_path, in_project("AUT-7", "proj-1", THEIRS), broken)

    for _ in range(2):
        report = feeder.feed_once()
        assert (report.fed, report.refused) == ((), 0)
    assert rows(tmp_path / "orch.db") == {}
    assert wakes(tmp_path) == []
    assert flags(tmp_path) == set()
    assert github.pulls == {}


def test_an_unassigned_issue_in_an_allowlisted_project_is_invisible(tmp_path: Path) -> None:
    feeder, github, _ = feeder_for(tmp_path, in_project("AUT-7", "proj-1", None))

    assert feeder.feed_once().fed == ()
    assert rows(tmp_path / "orch.db") == {} and github.pulls == {}


def test_an_issue_assigned_on_the_allowlist_is_fed(tmp_path: Path) -> None:
    feeder, github, linear = feeder_for(tmp_path, in_project("AUT-7", "proj-1", ALSO_OURS))

    report = feeder.feed_once()

    assert report.fed == (TicketRef("acme/linear-app", "AUT-7", "linear"),)
    assert len(github.pulls) == 1
    assert linear.assignees == [{"proj-1": frozenset({OURS, ALSO_OURS})}]


def test_an_allowlisted_issue_is_still_refused_for_its_template(tmp_path: Path) -> None:
    broken = replace(in_project("AUT-7", "proj-1", OURS), body="No template at all.")
    feeder, github, _ = feeder_for(tmp_path, broken)

    report = feeder.feed_once()

    assert (report.fed, report.refused) == ((), 1)
    assert rows(tmp_path / "orch.db")["AUT-7"]["state"] == "refused-intake"
    assert len(wakes(tmp_path)) == 1


def test_an_allowlisted_issue_moved_by_an_untrusted_user_is_not_fed(tmp_path: Path) -> None:
    feeder, github, _ = feeder_for(
        tmp_path, in_project("AUT-7", "proj-1", OURS, applied_by="someone-else")
    )

    assert feeder.feed_once().fed == ()
    assert rows(tmp_path / "orch.db") == {}


def test_a_sibling_project_without_an_allowlist_is_not_filtered(tmp_path: Path) -> None:
    feeder, github, _ = feeder_for(
        tmp_path,
        in_project("AUT-7", "proj-2", THEIRS, created_at=10.0),
        in_project("AUT-8", "proj-2", None, created_at=20.0),
        in_project("AUT-9", "proj-1", THEIRS, created_at=30.0),
    )

    seen: list[str] = []
    for _ in range(3):
        seen += fed(feeder.feed_once())

    assert sorted(seen) == ["AUT-7", "AUT-8"]
    assert "AUT-9" not in rows(tmp_path / "orch.db")


def test_no_allowlist_keeps_todays_intake(tmp_path: Path) -> None:
    feeder, _, linear = feeder_for(
        tmp_path, linear_issue("AUT-7"), orch=TWO_PROJECTS.replace("{assignees}", "")
    )

    assert fed(feeder.feed_once()) == ["AUT-7"]
    assert linear.assignees == [{}]


def test_an_issue_from_an_unwatched_project_is_dropped_when_an_allowlist_is_set(
    tmp_path: Path,
) -> None:
    feeder, _, _ = feeder_for(
        tmp_path, in_project("AUT-7", "proj-9", OURS), in_project("AUT-8", None, OURS)
    )

    assert feeder.feed_once().fed == ()
    assert rows(tmp_path / "orch.db") == {}


def test_an_allowlisted_project_is_queried_with_its_assignees_alone() -> None:
    source = PagedLinearSource([[]])
    client = LinearIntakeClient(source, {"proj-1": "acme/app", "proj-2": "acme/app"})

    client.linear_intake(
        frozenset({"proj-1", "proj-2"}), "In Progress", {"proj-1": frozenset({OURS, ALSO_OURS})}
    )

    assert [(doc["query"], doc["variables"]) for doc in source.documents] == [
        (LINEAR_INTAKE_QUERY,
         {"projects": ["proj-2"], "state": "In Progress", "after": None}),
        (LINEAR_ASSIGNED_INTAKE_QUERY,
         {"projects": ["proj-1"], "state": "In Progress", "assignees": [OURS, ALSO_OURS],
          "after": None}),
    ]
    assert "assignee: { id: { in: $assignees } }" in LINEAR_ASSIGNED_INTAKE_QUERY
    assert "project: { id: { in: $projects } }" in LINEAR_ASSIGNED_INTAKE_QUERY
    assert "assignee: { id:" not in LINEAR_INTAKE_QUERY


def test_only_allowlisted_projects_skip_the_unfiltered_query() -> None:
    source = PagedLinearSource([[]])
    client = LinearIntakeClient(source, {"proj-1": "acme/app"})

    client.linear_intake(frozenset({"proj-1"}), "In Progress", {"proj-1": frozenset({OURS})})

    assert [doc["query"] for doc in source.documents] == [LINEAR_ASSIGNED_INTAKE_QUERY]


def test_without_an_allowlist_one_unfiltered_query_reads_every_project() -> None:
    source = PagedLinearSource([[]])
    client = LinearIntakeClient(source, {"proj-1": "acme/app", "proj-2": "acme/app"})

    client.linear_intake(frozenset({"proj-1", "proj-2"}), "In Progress", {})

    assert [(doc["query"], doc["variables"]["projects"]) for doc in source.documents] == [
        (LINEAR_INTAKE_QUERY, ["proj-1", "proj-2"]),
    ]


OPEN_GROUP: tuple[str, ...] = ()


class GroupedLinearSource:
    def __init__(
        self,
        pages: dict[tuple[str, ...], list[list[dict]]],
        *,
        endless: tuple[str, ...] | None = None,
        cursorless: tuple[str, ...] | None = None,
    ):
        self.pages = pages
        self.endless = endless
        self.cursorless = cursorless
        self.documents: list[dict] = []

    def reads(self, group: tuple[str, ...]) -> list[str | None]:
        return [doc["variables"]["after"] for doc in self.documents
                if tuple(doc["variables"].get("assignees", OPEN_GROUP)) == group]

    def _linear_request(self, document: dict) -> dict:
        self.documents.append(document)
        variables = document["variables"]
        if document["query"] == LINEAR_RELATIONS_QUERY:
            return {"data": {"issue": {"inverseRelations": {"nodes": [blocker("AUT-99")]}}}}
        group = tuple(variables.get("assignees", OPEN_GROUP))
        name = group[0] if group else "open"
        index = 0 if variables["after"] is None else int(variables["after"].removeprefix(f"{name}-"))
        pages = self.pages[group]
        more = group in (self.endless, self.cursorless) or index + 1 < len(pages)
        cursor = f"{name}-{index + 1}" if more and group != self.cursorless else None
        return {"data": {"issues": {
            "nodes": pages[index] if index < len(pages) else [],
            "pageInfo": {"hasNextPage": more, "endCursor": cursor},
        }}}


def blocker(identifier: str) -> dict:
    return {"type": "blocks", "issue": {"identifier": identifier, "state": {"type": "started"}}}


def owned_node(number: int, project: str, assignee: str, **fields) -> dict:
    return {**linear_node(number), "project": {"id": project}, "assignee": {"id": assignee}, **fields}


@pytest.mark.parametrize("backwards", [False, True])
def test_identical_allowlists_share_one_assigned_query(backwards: bool) -> None:
    source = PagedLinearSource([[]])
    projects = ["proj-1", "proj-2", "proj-3", "proj-4", "proj-5"]
    shared, overlapping = [OURS, ALSO_OURS], [ALSO_OURS, THEIRS]
    allowlists = [("proj-4", shared), ("proj-1", shared), ("proj-2", overlapping), ("proj-3", shared)]
    if backwards:
        allowlists = [(project, users[::-1]) for project, users in reversed(allowlists)]
    client = LinearIntakeClient(source, dict.fromkeys(projects, "acme/app"))

    client.linear_intake(
        frozenset(projects), "In Progress", {project: frozenset(users) for project, users in allowlists}
    )

    assert [(doc["query"], doc["variables"]) for doc in source.documents] == [
        (LINEAR_INTAKE_QUERY, {"projects": ["proj-5"], "state": "In Progress", "after": None}),
        (LINEAR_ASSIGNED_INTAKE_QUERY,
         {"projects": ["proj-1", "proj-3", "proj-4"], "state": "In Progress",
          "assignees": [OURS, ALSO_OURS], "after": None}),
        (LINEAR_ASSIGNED_INTAKE_QUERY,
         {"projects": ["proj-2"], "state": "In Progress", "assignees": [ALSO_OURS, THEIRS], "after": None}),
    ]


def test_an_empty_allowlist_makes_no_request() -> None:
    source = PagedLinearSource([[owned_node(7, "proj-2", OURS)]])
    client = LinearIntakeClient(source, {"proj-1": "acme/app", "proj-2": "acme/app"})
    allowlists = {"proj-1": frozenset(), "proj-2": frozenset({OURS})}

    assert client.linear_intake(frozenset({"proj-1"}), "In Progress", allowlists) == []
    assert source.documents == []

    found = client.linear_intake(frozenset({"proj-1", "proj-2"}), "In Progress", allowlists)
    assert [item.key for item in found] == ["AUT-7"]
    assert [doc["variables"]["projects"] for doc in source.documents] == [["proj-2"]]


def test_projects_of_different_repos_are_refused_before_any_read() -> None:
    source = PagedLinearSource([[]])
    client = LinearIntakeClient(source, {"proj-1": "acme/app", "proj-2": "acme/other"})
    allowlists = {"proj-1": frozenset({OURS}), "proj-2": frozenset({OURS})}

    with pytest.raises(GitHubAdapterError, match="one repo"):
        client.linear_intake(frozenset(allowlists), "In Progress", allowlists)
    assert source.documents == []


THREE_GROUPS = dict.fromkeys(["proj-1", "proj-2", "proj-3", "proj-4"], "acme/app")
THREE_ALLOWLISTS = {
    "proj-1": frozenset({OURS}), "proj-2": frozenset({THEIRS}), "proj-3": frozenset({OURS}),
}


def test_each_group_pages_independently() -> None:
    source = GroupedLinearSource({
        OPEN_GROUP: [[owned_node(1, "proj-4", ALSO_OURS)]],
        (OURS,): [[owned_node(2, "proj-1", OURS)], [owned_node(3, "proj-3", OURS)]],
        (THEIRS,): [[owned_node(4, "proj-2", THEIRS)]],
    })

    found = LinearIntakeClient(source, THREE_GROUPS).linear_intake(
        frozenset(THREE_GROUPS), "In Progress", THREE_ALLOWLISTS
    )

    assert [item.key for item in found] == ["AUT-1", "AUT-2", "AUT-3", "AUT-4"]
    assert source.reads(OPEN_GROUP) == [None]
    assert source.reads((OURS,)) == [None, f"{OURS}-1"]
    assert source.reads((THEIRS,)) == [None]


@pytest.mark.parametrize(
    ("fault", "message"), [("cursorless", "endCursor"), ("endless", "over 40 pages")]
)
def test_a_failed_group_feeds_nothing(fault: str, message: str) -> None:
    source = GroupedLinearSource({
        OPEN_GROUP: [[owned_node(1, "proj-4", ALSO_OURS)]],
        (OURS,): [[owned_node(2, "proj-1", OURS)]],
        (THEIRS,): [[owned_node(4, "proj-2", THEIRS)]],
    }, **{fault: (THEIRS,)})

    with pytest.raises(GitHubAdapterError, match=message):
        LinearIntakeClient(source, THREE_GROUPS).linear_intake(
            frozenset(THREE_GROUPS), "In Progress", THREE_ALLOWLISTS
        )
    assert (source.reads(OPEN_GROUP), source.reads((OURS,))) == ([None], [None])
    assert len(source.reads((THEIRS,))) == (LINEAR_INTAKE_MAX_PAGES if fault == "endless" else 1)


class PagedStateLinear(FakeLinear):
    """The real client over a fake transport where one state's pages never end."""

    def __init__(self, nodes: dict[str, dict], endless: str):
        super().__init__()
        self.nodes = nodes
        self.endless = endless
        self.reads: list[str] = []
        self.client = LinearIntakeClient(self, dict.fromkeys(["proj-1", "proj-2"], "acme/linear-app"))

    def linear_intake(self, project_ids, state, assignees):
        return self.client.linear_intake(project_ids, state, assignees)

    def _linear_request(self, document: dict) -> dict:
        state = document["variables"]["state"]
        self.reads.append(state)
        more = state == self.endless
        return {"data": {"issues": {
            "nodes": [self.nodes[state]],
            "pageInfo": {"hasNextPage": more, "endCursor": f"page-{len(self.reads)}" if more else None},
        }}}


@pytest.mark.parametrize(
    ("endless", "fed_keys", "queued"),
    [("Triage", ["AUT-7"], 0), ("In Progress", [], 1)],
    ids=["natural-state-capped", "regular-state-capped"],
)
def test_a_capped_state_leaves_the_other_state_feeding(
    tmp_path: Path, endless: str, fed_keys: list[str], queued: int
) -> None:
    def entered(number: int, state: str) -> dict:
        moved = {"createdAt": "2026-11-12T21:00:00Z", "actor": {"id": "max-linear-id"},
                 "toState": {"name": state}}
        return owned_node(number, "proj-1", OURS, description=linear_issue("AUT-7").body,
                          history={"nodes": [moved]})

    linear = PagedStateLinear(
        {"In Progress": entered(7, "In Progress"), "Triage": entered(8, "Triage")}, endless
    )
    shared = ALLOWLIST + f"        proj-2: [{OURS}, {ALSO_OURS}]\n"
    orch = TWO_PROJECTS.replace("{assignees}", "      natural_linear_state: Triage\n" + shared)
    feeder, _, _, _ = make_feeder(tmp_path, orch=orch, linear=linear, factory_text=LINEAR_FACTORY_MD)
    messages: list[str] = []
    feeder.log = messages.append

    report = feeder.feed_once()

    assert (fed(report), report.natural_queued, report.errors) == (fed_keys, queued, 1)
    assert any("Linear intake has over 40 pages" in line for line in messages)
    other = "In Progress" if endless == "Triage" else "Triage"
    assert (linear.reads.count(endless), linear.reads.count(other)) == (LINEAR_INTAKE_MAX_PAGES, 1)


def test_grouped_nodes_keep_their_own_fields() -> None:
    moved_by_other = {"nodes": [
        {"createdAt": "2026-11-12T21:00:00Z", "actor": {"id": "other"}, "toState": {"name": "In Progress"}},
    ]}
    source = GroupedLinearSource({(OURS, ALSO_OURS): [[
        owned_node(1, "proj-1", OURS, inverseRelations={
            "nodes": [blocker("AUT-50")], "pageInfo": {"hasNextPage": True, "endCursor": "rel-1"},
        }),
        owned_node(2, "proj-2", ALSO_OURS, history=moved_by_other),
    ]]})
    allowlists = dict.fromkeys(["proj-1", "proj-2"], frozenset({OURS, ALSO_OURS}))

    found = LinearIntakeClient(source, dict.fromkeys(allowlists, "acme/app")).linear_intake(
        frozenset(allowlists), "In Progress", allowlists
    )

    assert [
        (item.linear_project, item.assignee, item.applied_by, item.branch,
         [identifier for identifier, _ in item.blocked_by])
        for item in found
    ] == [
        ("proj-1", OURS, "max", "max/aut-1", ["AUT-50", "AUT-99"]),
        ("proj-2", ALSO_OURS, "other", "max/aut-2", []),
    ]


def test_grouped_results_still_pass_the_assignee_gate() -> None:
    allowlists = dict.fromkeys(["proj-1", "proj-2"], frozenset({OURS}))
    project = Project(
        "acme/app", linear_project_ids=frozenset(allowlists), shared_repo=True,
        intake=Intake(linear_state="In Progress", linear_assignees=allowlists),
    )
    source = GroupedLinearSource({(OURS,): [[
        owned_node(1, "proj-1", OURS), owned_node(2, "proj-2", THEIRS), owned_node(3, "proj-9", OURS),
    ]]})

    found = LinearIntakeClient(source, dict.fromkeys(allowlists, "acme/app")).linear_intake(
        frozenset(allowlists), "In Progress", allowlists
    )

    assert [item.key for item in found if assignee_allowed(project, item)] == ["AUT-1"]


def test_the_intake_reads_each_issues_project_and_assignee() -> None:
    assigned = {**linear_node(7), "project": {"id": "proj-1"}, "assignee": {"id": OURS}}
    unassigned = {**linear_node(8), "project": {"id": "proj-1"}, "assignee": None}
    source = FakeLinearSource({"issues": {"nodes": [assigned, unassigned]}})

    found = LinearIntakeClient(source, {"proj-1": "acme/app"}).linear_intake(
        frozenset({"proj-1"}), "In Progress", {}
    )

    assert [(item.key, item.linear_project, item.assignee) for item in found] == [
        ("AUT-7", "proj-1", OURS), ("AUT-8", "proj-1", None),
    ]


SHARED = TWO_PROJECTS.replace("poll_seconds: 60", "poll_seconds: 60\nfactory_owner: alice").replace(
    "    factory_ref: dev\n", "    factory_ref: dev\n    shared_repo: true\n"
)
BOTH = f"      linear_assignees:\n        proj-1: [{OURS}]\n        proj-2: [{ALSO_OURS}]\n"
SHARED_GITHUB = GITHUB_ORCH.replace("poll_seconds: 60", "poll_seconds: 60\nfactory_owner: alice").replace(
    "    factory_ref: main\n", "    factory_ref: main\n    shared_repo: true\n"
)
LOGINS = "      github_assignees: [Alice, alice-too]\n"


def read(tmp_path: Path, text: str):
    path = tmp_path / "orch.yml"
    path.write_text(text, encoding="utf-8")
    return load_orch_yml(path, allow_placeholders=True)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (SHARED.replace("{assignees}", ""),
         "projects[0] has shared_repo: true; set intake.linear_assignees for proj-1, proj-2"),
        (SHARED.replace("{assignees}", ALLOWLIST),
         "projects[0] has shared_repo: true; set intake.linear_assignees for proj-2"),
        (SHARED.split("    intake:\n")[0],
         "projects[0] has shared_repo: true; set intake.linear_assignees for proj-1, proj-2"),
        (SHARED_GITHUB, "projects[0] has shared_repo: true; set intake.github_assignees"),
        (SHARED_GITHUB.split("    intake:\n")[0], "projects[0] has shared_repo: true; set intake.github_assignees"),
    ],
    ids=["no-map", "one-project-missing", "no-intake", "github", "github-no-intake"],
)
def test_a_shared_repo_names_whose_tickets_it_takes(tmp_path: Path, text: str, message: str) -> None:
    config, findings = read(tmp_path, text)

    assert config is None
    assert errors(findings) == [message]


def test_a_shared_repo_with_every_assignee_setting_loads(tmp_path: Path) -> None:
    config, findings = read(tmp_path, SHARED.replace("{assignees}", BOTH))
    assert errors(findings) == [] and config is not None

    config, findings = read(tmp_path, SHARED_GITHUB + LOGINS)
    assert errors(findings) == [] and config is not None
    assert config.projects[0].github_takers == {"alice", "alice-too"}

    # A managed user's login ends in _<company>.
    config, findings = read(tmp_path, SHARED_GITHUB + "      github_assignees: [alice_acme]\n")
    assert errors(findings) == [] and config is not None


@pytest.mark.parametrize("value", ["[]", "alice", "[7]", "['a b']", "{alice: 1}", "[REPLACE_WITH_YOUR_GITHUB_LOGIN]"])
def test_bad_github_assignees_are_a_config_error(tmp_path: Path, value: str) -> None:
    config, findings = read(tmp_path, GITHUB_ORCH + f"      github_assignees: {value}\n")

    assert config is None
    assert errors(findings) == [
        "projects[0].intake.github_assignees must be a non-empty list of GitHub logins"
    ]


def test_a_linear_project_cannot_set_github_assignees(tmp_path: Path) -> None:
    config, findings = load(tmp_path, LOGINS)

    assert config is None
    assert any("github_assignees is for GitHub projects" in item for item in errors(findings))


def test_a_shared_linear_repo_takes_nobody_it_does_not_name() -> None:
    project = Project(
        "acme/linear-app", linear_project_ids=frozenset({"proj-1", "proj-2"}), shared_repo=True,
        intake=Intake(linear_state="Todo", linear_assignees={"proj-1": frozenset({OURS})}),
    )

    def taken(where: Project, project_id: str | None, assignee: str | None) -> bool:
        return assignee_allowed(where, in_project("AUT-7", project_id, assignee))

    assert taken(project, "proj-1", OURS)
    assert not taken(project, "proj-1", THEIRS)
    assert not taken(project, "proj-1", None)
    assert not taken(project, "proj-2", OURS)
    assert not taken(project, None, OURS)
    bare = replace(project, intake=Intake(linear_state="Todo"))
    assert not taken(bare, "proj-1", OURS)
    assert taken(replace(bare, shared_repo=False), "proj-1", None)


@pytest.mark.parametrize(
    ("assignees", "taken"),
    [
        (("ALICE",), True), ((), False), (("bob",), False),
        (("alice", "bob"), False), (("bob", "alice"), False), (("alice", "alice-too"), False),
    ],
)
def test_a_github_issue_counts_with_one_assignee_only(assignees: tuple[str, ...], taken: bool) -> None:
    intake = Intake(label="factory:ready", github_assignees=frozenset({"alice", "alice-too"}))
    alone = Project("owner/app", intake=intake)
    ticket = replace(issue(7), assignees=assignees)

    assert assignee_allowed(alone, ticket) is taken
    assert assignee_allowed(replace(alone, shared_repo=True), ticket) is taken
    unset = Project("owner/app", intake=Intake(label="factory:ready"))
    assert assignee_allowed(unset, ticket)
    assert not assignee_allowed(replace(unset, shared_repo=True), ticket)


def github_feeder(tmp_path: Path, *issues, orch: str = SHARED_GITHUB + LOGINS):
    feeder, _, github, _ = make_feeder(tmp_path, orch=orch)
    github.issues["owner/app"] = list(issues)
    lines: list[str] = []
    feeder.log = lines.append
    return feeder, lines


def test_a_shared_github_repo_feeds_only_its_own_persons_issues(tmp_path: Path) -> None:
    feeder, lines = github_feeder(
        tmp_path,
        replace(issue(5), assignees=("bob",)), issue(6),
        replace(issue(7), assignees=("Alice",)),
        replace(issue(8), assignees=("bob", "alice")), replace(issue(9), assignees=("bob", "carol")),
    )

    seen = [name for _ in range(3) for name in fed(feeder.feed_once())]

    assert len(seen) == 1
    assert set(rows(tmp_path / "orch.db")) == {"7"}
    assert [line for line in lines if "assignees" in line] == [
        "feeder: owner/app#8 skipped: it has 2 assignees; leave one, so one Factory takes it"
    ]


def test_a_shared_linear_repo_does_not_query_an_unnamed_project(tmp_path: Path) -> None:
    feeder, _, linear = feeder_for(tmp_path, orch=SHARED.replace("{assignees}", BOTH))
    (project,) = feeder.config.projects
    partly = replace(project, intake=replace(project.intake, linear_assignees={"proj-1": frozenset({OURS})}))
    feeder.config = replace(feeder.config, projects=(partly,))
    feeder.feed_once()
    assert linear.queries == [(frozenset({"proj-1"}), "In Progress")]

    linear.queries.clear()
    nobody = replace(project, intake=replace(project.intake, linear_assignees={}))
    feeder.config = replace(feeder.config, projects=(nobody,))
    feeder.feed_once()
    assert linear.queries == []


@pytest.mark.parametrize("label", ["factory:ready", "factory:idea"])
def test_a_foreign_github_issue_costs_no_events_read(label: str, tmp_path: Path) -> None:
    listed = ("--paginate", f"repos/owner/app/issues?state=open&labels={quote(label, safe='')}&per_page=100")
    gh = RecordedGh()

    def item(number: int, *logins: str) -> dict:
        return {
            "number": number, "title": "T", "body": "", "labels": [{"name": label}],
            "created_at": "2026-11-12T20:00:00Z", "updated_at": "2026-11-12T20:00:00Z",
            "assignees": [{"login": login} for login in logins],
        }

    gh.route(listed, ok([item(1, "bob"), item(2), item(3, "alice"), item(4, "alice", "bob")]))
    gh.route(events(3), ok([
        {"event": "labeled", "label": {"name": label}, "actor": {"login": "maxharris1"}},
    ]))
    config, _ = read(tmp_path, SHARED_GITHUB + LOGINS)

    found = GitHubIntakeClient(gh).github_intake(
        "owner/app", label, partial(assignee_allowed, config.projects[0])
    )

    assert [(entry.key, entry.assignees, entry.applied_by) for entry in found] == [
        ("1", ("bob",), None), ("2", (), None), ("3", ("alice",), "maxharris1"),
        ("4", ("alice", "bob"), None),
    ]
    assert [call for call in gh.calls if "/events" in " ".join(call)] == [
        call for call in gh.calls if "/3/events" in " ".join(call)
    ]


def test_natural_intake_leaves_other_peoples_issues(tmp_path: Path) -> None:
    orch = SHARED_GITHUB + "      natural_label: factory:idea\n" + LOGINS
    feeder, _ = github_feeder(
        tmp_path,
        replace(issue(5, labels=("factory:idea",)), assignees=("bob",)),
        replace(issue(7, labels=("factory:idea",)), assignees=("alice",)),
        orch=orch,
    )
    listed = feeder.github.github_intake
    feeder.github.github_intake = lambda repo, label, takes=None: [
        entry for entry in listed(repo, label, takes) if label in entry.labels
    ]
    feeder.feed_once()

    with feeder.queue.connect() as connection:
        keys = [row[0] for row in connection.execute("SELECT dedupe_key FROM jobs WHERE action = 'intake-clarify'")]
    assert keys == ["intake-clarify:owner/app:7"]
