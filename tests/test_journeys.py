"""QA journeys named at intake (issue #1029, F-21a): the grammar and the map check."""

from __future__ import annotations

from pathlib import Path

import pytest

from lib.evidence.criteria import numbered
from lib.factory_md import load_factory_md
from lib.journeys import (
    NO_VERIFY,
    DiffFile,
    FeatureJourney,
    FeatureMap,
    Journey,
    QaCheck,
    QaCriterion,
    QaPlan,
    SurfaceMatch,
    diff_paths,
    load_feature_map,
    map_ids,
    map_problems,
    match_pr_surface,
    parse_features,
    parse_source_paths,
    problems,
    qa_plan,
    qa_tag,
    read_feature_map,
    skill_dir,
)

ROOT = Path(__file__).resolve().parents[1]


def test_features_parse_plain_and_new_ids() -> None:
    assert parse_features("create-note, search, new:bulk-export") == (
        (Journey("create-note"), Journey("search"), Journey("bulk-export", new=True)),
        (),
    )


@pytest.mark.parametrize("value", ["`create-note` `search`", "create-note,search", "create-note  search,"])
def test_features_split_on_commas_or_spaces_and_drop_backticks(value: str) -> None:
    assert parse_features(value)[0] == (Journey("create-note"), Journey("search"))


@pytest.mark.parametrize("value", [None, "", "none", "None"])
def test_no_features_or_none_names_no_journey(value: str | None) -> None:
    assert parse_features(value) == ((), ())


def test_a_repeated_id_is_one_journey() -> None:
    assert parse_features("search, search")[0] == (Journey("search"),)


@pytest.mark.parametrize("token", ["Create-Note", "-search", "new:", "new:Bad_id", "a" * 65, "x/y"])
def test_an_id_outside_the_grammar_is_bad(token: str) -> None:
    assert parse_features(f"search, {token}") == ((Journey("search"),), (token,))


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ("qa: Notes save offline.", QaCriterion("Notes save offline.")),
        ("QA : Notes save offline.", QaCriterion("Notes save offline.")),
        ("(qa) Notes save offline.", QaCriterion("Notes save offline.")),
        ("[qa] Notes save offline.", QaCriterion("Notes save offline.")),
        ("qa(create-note): Notes save.", QaCriterion("Notes save.", ("create-note",))),
        ("qa(create-note, `search`): Both.", QaCriterion("Both.", ("create-note", "search"))),
        ("qa(): Notes save.", QaCriterion("Notes save.")),
    ],
)
def test_a_qa_tag_marks_a_qa_criterion(item: str, expected: QaCriterion) -> None:
    assert qa_tag(item) == expected


@pytest.mark.parametrize("item", ["QA passes on the new screen.", "qualify: x", "The qa: tag is parsed."])
def test_text_without_a_leading_tag_is_not_a_qa_criterion(item: str) -> None:
    assert qa_tag(item) is None


def codes(found) -> list[str]:
    return [code for code, _ in found]


def test_well_formed_journeys_and_criteria_have_no_problems() -> None:
    journeys, bad = parse_features("create-note, new:bulk-export")
    qa = (QaCriterion("x"), QaCriterion("y", ("bulk-export",)))
    assert problems(journeys, bad, qa) == []


def test_a_bad_id_is_features_unknown_naming_the_grammar() -> None:
    [(code, reason)] = problems(*parse_features("Create-Note"), ())
    assert code == "features-unknown"
    assert "Create-Note" in reason and "[a-z0-9]" in reason


def test_a_qa_criterion_bound_to_an_unlisted_id_is_features_unbound() -> None:
    found = problems(*parse_features("search"), (QaCriterion("x", ("search", "export")),))
    assert codes(found) == ["features-unbound"]
    assert "export" in found[0][1] and "Features:" in found[0][1]


def test_qa_criteria_without_a_features_line_is_qa_no_features() -> None:
    found = problems((), (), (QaCriterion("x"), QaCriterion("y")))
    assert codes(found) == ["qa-no-features"]
    assert "Features:" in found[0][1]


def test_features_with_no_qa_criteria_is_fine() -> None:
    assert problems(*parse_features("search"), ()) == []


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        ((".cursor/skills/verify-app/SKILL.md", ".cursor/skills/verify-app/features/search.md"),
         ".cursor/skills/verify-app"),
        (("apps/web/.agents/skills/verify-app/SKILL.md",), "apps/web/.agents/skills/verify-app"),
        ((".cursor/skills/verify-app/SKILL.md", ".claude/skills/verify-app/SKILL.md"),
         ".claude/skills/verify-app"),
        (("a/verify-app/SKILL.md", "a/verify-app-x/verify-app/SKILL.md"), "a/verify-app-x/verify-app"),
        ((".claude/skills/verify-app-old/SKILL.md", ".claude/skills/xverify-app/SKILL.md", "verify-app/SKILL.md"),
         None),
    ],
    ids=["cursor", "nested", "first-sorted", "ls-files-order", "no-match"],
)
def test_the_verify_skill_is_found_where_the_qa_lane_finds_it(paths, expected) -> None:
    assert skill_dir(paths, "verify-app") == expected


def test_map_ids_are_the_markdown_files_named_by_id() -> None:
    names = ["README.md", "create-note.md", "search.md", "notes.txt", "Bad_Name.md", "drafts"]
    assert map_ids(names) == frozenset({"create-note", "search"})


def test_map_ids_match_known_ids_and_refuse_unknown_or_existing_new_ones() -> None:
    journeys, _ = parse_features("create-note, typo, new:bulk-export, new:search")
    found = map_problems(journeys, frozenset({"create-note", "search"}))
    assert codes(found) == ["features-unknown", "features-exists"]
    assert "typo" in found[0][1] and ".claude/skills" not in found[0][1]
    assert "search" in found[1][1]


def test_a_known_id_and_a_new_one_pass_the_map() -> None:
    journeys, _ = parse_features("create-note, new:bulk-export")
    assert map_problems(journeys, frozenset({"create-note"})) == []


def test_no_verify_skill_is_features_no_verify() -> None:
    assert NO_VERIFY[0] == "features-no-verify"
    assert "qa.verify" in NO_VERIFY[1]


SHA = "9b8a7c6d5e4f3021fedcba9876543210abcdef01"
JOURNEYS = (Journey("pricing"), Journey("start-free", new=True))


def plan(*checks: QaCheck) -> QaPlan:
    return QaPlan("verify-cleffy", SHA, JOURNEYS, checks)


@pytest.mark.parametrize(
    "checks",
    [
        (),
        (QaCheck("ac-2", ("pricing", "start-free"), "The button opens the sign-up form."),),
        (
            QaCheck("ac-1", ("pricing",), "Prices show in dollars."),
            QaCheck("ac-4", ("start-free",), "The free plan is chosen: no card asked."),
        ),
        (QaCheck("ac-1", ("pricing",), ""),),
    ],
)
def test_a_qa_plan_round_trips_through_its_brief_sections(checks) -> None:
    assert QaPlan.parse("\n".join(plan(*checks).render())) == plan(*checks)


def test_the_rendered_sections_name_the_skill_base_ids_and_new_journeys() -> None:
    assert plan(QaCheck("ac-2", ("pricing", "start-free"), "It opens.")).render() == [
        "### QA journeys",
        "- Verify skill: `verify-cleffy`",
        f"- Base: `{SHA}`",
        "- `pricing`",
        "- `new:start-free` (this PR adds `features/start-free.md` and its README row)",
        "",
        "### QA criteria",
        "- ac-2 [pricing, start-free]: It opens.",
    ]


def test_a_plan_with_no_checks_renders_no_criteria_section() -> None:
    assert "### QA criteria" not in plan().render()


def test_the_plan_is_read_from_around_the_rest_of_a_brief() -> None:
    text = "\n".join(["**Brief**", "", "### Acceptance criteria", "- It works.", "", *plan().render(),
                      "", "### Ticket", "```", "body", "```"])
    assert QaPlan.parse(text) == plan()


def test_qa_criteria_count_only_right_under_the_journeys() -> None:
    checks = plan(QaCheck("ac-2", ("pricing",), "It opens.")).render()
    moved = [*checks[:5], "", "### Ticket", "body", *checks[5:]]
    assert QaPlan.parse("\n".join(moved)) == plan()


@pytest.mark.parametrize("text", [None, "", "### Ticket\n```\nbody\n```"])
def test_a_brief_without_qa_journeys_has_no_plan(text) -> None:
    assert QaPlan.parse(text) is None


def test_a_block_inside_a_fence_is_no_plan() -> None:
    assert QaPlan.parse("\n".join(["### Ticket", "````", *plan().render(), "````"])) is None


@pytest.mark.parametrize(
    ("line", "replacement"),
    [
        ("- `pricing`", "- `Pricing Page`"),
        ("- `pricing`", "- pricing"),
        (f"- Base: `{SHA}`", "- Base: main"),
        ("- Verify skill: `verify-cleffy`", "- Verify: `verify-cleffy`"),
        ("- ac-2 [pricing]: It opens.", "- ac-2: It opens."),
        ("- ac-2 [pricing]: It opens.", "- ac2 [pricing]: It opens."),
    ],
)
def test_a_malformed_line_makes_the_whole_block_no_plan(line: str, replacement: str) -> None:
    text = "\n".join(plan(QaCheck("ac-2", ("pricing",), "It opens.")).render())
    assert line in text
    assert QaPlan.parse(text.replace(line, replacement)) is None


def test_a_block_missing_the_skill_or_base_is_no_plan() -> None:
    text = "\n".join(plan().render())
    assert QaPlan.parse(text.replace(f"- Base: `{SHA}`\n", "")) is None
    assert QaPlan.parse(text.replace("- Verify skill: `verify-cleffy`\n", "")) is None


CRITERIA_BODY = "\n".join([
    "## Acceptance criteria",
    "- [ ] The API returns 201.",
    "- [ ] The operator runs `orch migrate` on the box.",
    "- [ ] qa: The button opens the sign-up form.",
    "- [ ] qa(start-free): The free plan is chosen.",
])


def test_qa_checks_take_the_evidence_ids_and_resolve_their_journeys() -> None:
    criteria = [(criterion.id, criterion.text) for criterion in numbered(CRITERIA_BODY)]
    assert qa_plan("verify-cleffy", SHA, JOURNEYS, criteria) == plan(
        QaCheck("ac-3", ("pricing", "start-free"), "The button opens the sign-up form."),
        QaCheck("ac-4", ("start-free",), "The free plan is chosen."),
    )


def test_journeys_with_no_qa_criteria_plan_no_checks() -> None:
    assert qa_plan("verify-cleffy", SHA, JOURNEYS, [("ac-1", "It works.")]) == plan()


EDITED = QaPlan("verify-app", "a" * 40, (Journey("pricing"),), (QaCheck("ac-2", ("pricing",), "Page shows a warning"),))


@pytest.mark.parametrize(
    "items, expected",
    [
        (["Migration adds a column", "qa: Page shows a warning", "Validation"], None),
        (["qa: Page shows a warning", "Validation"], ("ac-1", "ac-1's qa tag changed after the brief")),
        (["Migration", "Page shows a warning", "Validation"], ("ac-2", "ac-2's qa tag changed after the brief")),
        (["Migration"], ("ac-2", "ac-2 is not in the ticket any more")),
        (["Migration", "qa(other): Page", "Validation"], ("ac-2", "ac-2's qa tag changed after the brief")),
    ],
    ids=["same", "renumbered", "untagged", "gone", "rebound"],
)
def test_a_plan_names_the_first_criterion_whose_qa_tag_no_longer_matches(
    items: list[str], expected: tuple[str, str] | None
) -> None:
    assert EDITED.edited((f"ac-{n}", item) for n, item in enumerate(items, start=1)) == expected


def _real_factory_surface() -> tuple[tuple[str, ...], FeatureMap]:
    config, findings = load_factory_md(ROOT / "factory.md")
    assert findings == []
    assert config is not None and config.qa is not None and config.qa.verify is not None
    features_dir = ROOT / "skills" / "factory" / "verify-factory" / "features"
    files = {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(features_dir.iterdir())
        if path.is_file()
    }
    feature_map = load_feature_map(config.qa.verify, "skills/factory/verify-factory", files)
    return config.qa.paths, feature_map


def test_parse_source_paths_handles_bullets_globs_normalization_and_filters_invalid() -> None:
    text = "\n".join([
        "# CLI Scratch DB",
        "",
        "## Gotchas",
        "- `ignored/outside.py`",
        "",
        "```markdown",
        "## Source paths",
        "- `ignored/inside-fence.py`",
        "```",
        "",
        "~~~",
        "## Source paths",
        "- `ignored/tilde-fence.py`",
        "~~~",
        "",
        "## Source paths",
        "- `bin/orch`",
        "* ././lib/cli.py",
        "+ `lib/dashboard_pages/`",
        "- lib/dashboard*.py",
        "- `lib/dashboard_static/**`",
        "- `./bin/orch`",
        "- This is a prose bullet mentioning `lib/cli.py`.",
        "- `lib/cli.py` has trailing prose",
        "- `/etc/passwd`",
        "- `../escape.py`",
        "- `lib/../escape.py`",
        "- `lib//double.py`",
        "- `lib/dir//`",
        "- `has space.py`",
        "- `./`",
        "",
        "### Subheading ends H2 collection",
        "- `ignored/under-h3.py`",
        "",
        "## source paths",
        "- `lib/trace.py`",
    ])
    assert parse_source_paths(text) == (
        "bin/orch",
        "lib/cli.py",
        "lib/dashboard_pages/",
        "lib/dashboard*.py",
        "lib/dashboard_static/**",
        "lib/trace.py",
    )


def test_parse_source_paths_returns_empty_for_legacy_journey_without_section() -> None:
    legacy = "# Legacy Journey\n\n## Sub-features\n- `one` does something.\n\n## Gotchas\n- Watch out.\n"
    assert parse_source_paths(legacy) == ()


def test_read_feature_map_filters_non_ids_without_reading_them() -> None:
    calls: list[str] = []
    contents = {
        "skills/verify-app/features/alpha.md": "# Alpha\n\n## Source paths\n- `src/alpha.py`\n",
        "skills/verify-app/features/beta.md": "# Beta\n",
    }

    def reader(path: str) -> str:
        calls.append(path)
        return contents[path]

    feature_map = read_feature_map(
        "verify-app",
        "./skills/verify-app/",
        ["README.md", "notes.txt", "Bad_Name.md", "beta.md", "alpha.md"],
        reader,
    )
    assert calls == [
        "skills/verify-app/features/alpha.md",
        "skills/verify-app/features/beta.md",
    ]
    assert feature_map == FeatureMap(
        verify="verify-app",
        skill_dir="skills/verify-app",
        journeys=(
            FeatureJourney("alpha", "skills/verify-app/features/alpha.md", ("src/alpha.py",)),
            FeatureJourney("beta", "skills/verify-app/features/beta.md", ()),
        ),
    )


def test_read_feature_map_supports_empty_skill_dir() -> None:
    feature_map = read_feature_map(
        "verify-app",
        "./",
        ["alpha.md"],
        lambda path: f"## Source paths\n- `src/{path}`\n",
    )
    assert feature_map == FeatureMap(
        verify="verify-app",
        skill_dir="",
        journeys=(FeatureJourney("alpha", "features/alpha.md", ("src/features/alpha.md",)),),
    )


def test_load_feature_map_accepts_basename_and_repo_relative_keys() -> None:
    files = {
        "README.md": "# Map\n",
        "notes.txt": "ignored\n",
        "Bad_Name.md": "## Source paths\n- `bad.py`\n",
        "skills/verify-app/SKILL.md": "# Skill\n",
        "other/features/foreign.md": "## Source paths\n- `foreign.py`\n",
        "alpha.md": "## Source paths\n- `src/alpha.py`\n",
        "./skills/verify-app/features/beta.md": "## Source paths\n- `src/beta/**`\n",
    }
    feature_map = load_feature_map("verify-app", "./skills/verify-app/", files)
    assert feature_map == FeatureMap(
        verify="verify-app",
        skill_dir="skills/verify-app",
        journeys=(
            FeatureJourney("alpha", "skills/verify-app/features/alpha.md", ("src/alpha.py",)),
            FeatureJourney("beta", "skills/verify-app/features/beta.md", ("src/beta/**",)),
        ),
    )


def test_diff_paths_normalizes_includes_previous_path_and_deduplicates() -> None:
    assert diff_paths([
        "  ./bin/orch  ",
        DiffFile("././scripts/orch", previous_path="./bin/orch"),
        DiffFile("lib/cli.py", previous_path=None),
        DiffFile("lib/trace.py", previous_path="   "),
        "",
        "./",
        "lib/cli.py",
    ]) == ("bin/orch", "scripts/orch", "lib/cli.py", "lib/trace.py")


def test_match_pr_surface_factory_cli_and_dashboard_source_paths() -> None:
    qa_paths, feature_map = _real_factory_surface()

    cli_match = match_pr_surface(["bin/orch"], qa_paths=qa_paths, feature_map=feature_map)
    assert cli_match.matched is True
    assert bool(cli_match) is True
    assert cli_match == SurfaceMatch(
        qa_paths=(),
        journeys=("cli-scratch-db",),
        journey_files=(),
        source_path_journeys=("cli-scratch-db",),
        associated_journeys=(),
        matched_paths=("bin/orch",),
    )

    tickets_match = match_pr_surface(
        ["lib/dashboard_pages/tickets.py"], qa_paths=qa_paths, feature_map=feature_map
    )
    assert tickets_match.matched is True
    assert tickets_match.qa_paths == ("lib/dashboard_pages/tickets.py",)
    assert tickets_match.source_path_journeys == ("dashboard-mission-control", "dashboard-tickets-tree")
    assert tickets_match.journeys == ("dashboard-mission-control", "dashboard-tickets-tree")
    assert tickets_match.matched_paths == ("lib/dashboard_pages/tickets.py",)

    for path in ("lib/dashboard_direct.py", "lib/dashboard_telemetry.py"):
        hit = match_pr_surface([path], qa_paths=qa_paths, feature_map=feature_map)
        assert hit.source_path_journeys == ("dashboard-ticket-run",), path

    shared_match = match_pr_surface(
        ["deploy/qa-dashboard-lane.py"], qa_paths=qa_paths, feature_map=feature_map
    )
    assert shared_match.matched is True
    assert shared_match.qa_paths == ("deploy/qa-dashboard-lane.py",)
    assert shared_match.source_path_journeys == (
        "cli-scratch-db",
        "dashboard-backlog-gates",
        "dashboard-inbox-acts",
        "dashboard-inbox-capability",
        "dashboard-inbox-linear-branch",
        "dashboard-inbox-order",
        "dashboard-inbox-repos",
        "dashboard-mission-control",
        "dashboard-qa-lane",
        "dashboard-qa-run",
        "dashboard-ticket-run",
        "dashboard-tickets-tree",
    )
    assert shared_match.journeys == shared_match.source_path_journeys


def test_match_pr_surface_factory_cli_handlers_pr_2525_and_shared_dashboard_runtime() -> None:
    qa_paths, feature_map = _real_factory_surface()

    for path in ("lib/status.py", "lib/commands/db.py", "lib/commands/common.py", "lib/commands/job.py"):
        hit = match_pr_surface([path], qa_paths=qa_paths, feature_map=feature_map, qa_plan=None)
        assert hit.matched is True, path
        assert hit.qa_paths == (), path
        assert hit.source_path_journeys == ("cli-scratch-db",), path
        assert hit.journeys == ("cli-scratch-db",), path
        assert hit.matched_paths == (path,), path

    pr_2525_files = [
        "lib/dispatch/tracking.py",
        "lib/dispatch/types.py",
        "lib/feeder.py",
        "lib/poll_source.py",
        "lib/status.py",
        "tests/test_feeder_untracked.py",
    ]
    pr_2525_match = match_pr_surface(pr_2525_files, qa_paths=qa_paths, feature_map=feature_map, qa_plan=None)
    assert pr_2525_match.matched is True
    assert pr_2525_match.qa_paths == ()
    assert pr_2525_match.source_path_journeys == ("cli-scratch-db",)
    assert pr_2525_match.journeys == ("cli-scratch-db",)
    assert pr_2525_match.matched_paths == ("lib/status.py",)

    shared = ("dashboard-backlog-gates", "dashboard-inbox-order", "dashboard-inbox-repos",
              "dashboard-mission-control")
    for path, journeys in (
        ("deploy/factory-dashboard-http.py", tuple(sorted((*shared, "dashboard-inbox-acts")))),
        ("lib/dashboard_static/js/common_tail.js", shared),
    ):
        hit = match_pr_surface([path], qa_paths=qa_paths, feature_map=feature_map)
        assert hit.matched is True, path
        assert hit.source_path_journeys == journeys, path
        assert hit.journeys == journeys, path


def test_match_pr_surface_path_only_match_and_empty_qa_paths() -> None:
    qa_paths, feature_map = _real_factory_surface()

    real_path_only = match_pr_surface(
        ["lib/dashboard_static/js/accounts.js"], qa_paths=qa_paths, feature_map=feature_map
    )
    assert real_path_only.matched is True
    assert real_path_only == SurfaceMatch(
        qa_paths=("lib/dashboard_static/js/accounts.js",),
        journeys=(),
        journey_files=(),
        source_path_journeys=(),
        associated_journeys=(),
        matched_paths=("lib/dashboard_static/js/accounts.js",),
    )

    synthetic_map = FeatureMap("verify-app", "skills/verify-app", (FeatureJourney("home", "skills/verify-app/features/home.md", ("web/home.tsx",)),))
    synthetic_hit = match_pr_surface(["web/about.tsx"], qa_paths=("web/**",), feature_map=synthetic_map)
    assert synthetic_hit.matched is True
    assert synthetic_hit.qa_paths == ("web/about.tsx",)
    assert synthetic_hit.journeys == ()

    empty_qa = match_pr_surface(["web/about.tsx"], qa_paths=(), feature_map=synthetic_map)
    assert empty_qa.matched is False
    assert bool(empty_qa) is False
    assert empty_qa == SurfaceMatch()


def test_match_pr_surface_direct_journey_edits_ignore_readme_and_nested_files() -> None:
    qa_paths, feature_map = _real_factory_surface()

    edited = match_pr_surface(
        ["skills/factory/verify-factory/features/cli-scratch-db.md"],
        qa_paths=qa_paths,
        feature_map=feature_map,
    )
    assert edited == SurfaceMatch(
        qa_paths=(),
        journeys=("cli-scratch-db",),
        journey_files=("cli-scratch-db",),
        source_path_journeys=(),
        associated_journeys=(),
        matched_paths=("skills/factory/verify-factory/features/cli-scratch-db.md",),
    )

    added_or_deleted = match_pr_surface(
        ["skills/factory/verify-factory/features/new-flow.md"],
        qa_paths=qa_paths,
        feature_map=feature_map,
    )
    assert added_or_deleted.matched is True
    assert added_or_deleted.journey_files == ("new-flow",)
    assert added_or_deleted.journeys == ("new-flow",)

    readme_only = match_pr_surface(
        [
            "skills/factory/verify-factory/features/README.md",
            "skills/factory/verify-factory/features/nested/cli-scratch-db.md",
        ],
        qa_paths=qa_paths,
        feature_map=feature_map,
    )
    assert readme_only.matched is False
    assert readme_only == SurfaceMatch()


def test_match_pr_surface_matches_renames_out_of_scope() -> None:
    qa_paths, feature_map = _real_factory_surface()

    cli_rename = match_pr_surface(
        [DiffFile("scripts/orch", previous_path="bin/orch")],
        qa_paths=qa_paths,
        feature_map=feature_map,
    )
    assert cli_rename.matched is True
    assert cli_rename.source_path_journeys == ("cli-scratch-db",)
    assert cli_rename.matched_paths == ("bin/orch",)

    qa_path_rename = match_pr_surface(
        [DiffFile("lib/other.js", previous_path="lib/dashboard_static/js/accounts.js")],
        qa_paths=qa_paths,
        feature_map=feature_map,
    )
    assert qa_path_rename.matched is True
    assert qa_path_rename.qa_paths == ("lib/dashboard_static/js/accounts.js",)
    assert qa_path_rename.journeys == ()

    journey_rename = match_pr_surface(
        [DiffFile("docs/old.md", previous_path="skills/factory/verify-factory/features/cli-scratch-db.md")],
        qa_paths=qa_paths,
        feature_map=feature_map,
    )
    assert journey_rename.matched is True
    assert journey_rename.journey_files == ("cli-scratch-db",)
    assert journey_rename.matched_paths == ("skills/factory/verify-factory/features/cli-scratch-db.md",)


def test_match_pr_surface_unrelated_empty_skill_only_and_invalid_qa_plan() -> None:
    qa_paths, feature_map = _real_factory_surface()
    valid_plan = QaPlan("verify-factory", SHA, (Journey("cli-scratch-db"),), ())

    assert match_pr_surface(["docs/notes.md"], qa_paths=qa_paths, feature_map=feature_map).matched is False
    assert match_pr_surface([], qa_paths=qa_paths, feature_map=feature_map, qa_plan=valid_plan).matched is False
    assert match_pr_surface(
        ["skills/factory/verify-factory/SKILL.md"],
        qa_paths=qa_paths,
        feature_map=feature_map,
        qa_plan=valid_plan,
    ).matched is False

    wrong_verify = QaPlan("verify-other", SHA, (Journey("cli-scratch-db"),), ())
    assert match_pr_surface(
        ["docs/notes.md"], qa_paths=qa_paths, feature_map=feature_map, qa_plan=wrong_verify
    ).matched is False

    unknown_journey = QaPlan("verify-factory", SHA, (Journey("does-not-exist"),), ())
    assert match_pr_surface(
        ["docs/notes.md"], qa_paths=qa_paths, feature_map=feature_map, qa_plan=unknown_journey
    ).matched is False

    new_journey = QaPlan("verify-factory", SHA, (Journey("brand-new", new=True),), ())
    matched_new = match_pr_surface(
        ["docs/notes.md"], qa_paths=qa_paths, feature_map=feature_map, qa_plan=new_journey
    )
    assert matched_new.matched is True
    assert matched_new.associated_journeys == ("brand-new",)
    assert matched_new.journeys == ("brand-new",)
    assert matched_new.matched_paths == ()


def test_match_pr_surface_legacy_map_without_source_paths_and_no_feature_map() -> None:
    legacy_map = load_feature_map(
        "verify-legacy",
        ".claude/skills/verify-legacy",
        {
            "README.md": "# Feature map\n",
            "checkout.md": "# Checkout\n\n## Sub-features\n- `pay` submits.\n",
        },
    )
    assert legacy_map.journeys == (
        FeatureJourney("checkout", ".claude/skills/verify-legacy/features/checkout.md", ()),
    )

    unannotated = match_pr_surface(
        ["src/billing.py"], qa_paths=("web/**",), feature_map=legacy_map
    )
    assert unannotated.matched is False

    legacy_plan = QaPlan("verify-legacy", SHA, (Journey("checkout"),), ())
    via_plan = match_pr_surface(
        ["src/billing.py"], qa_paths=("web/**",), feature_map=legacy_map, qa_plan=legacy_plan
    )
    assert via_plan == SurfaceMatch(
        qa_paths=(),
        journeys=("checkout",),
        journey_files=(),
        source_path_journeys=(),
        associated_journeys=("checkout",),
        matched_paths=(),
    )

    via_qa_paths = match_pr_surface(
        ["web/cart.tsx"], qa_paths=("web/**",), feature_map=legacy_map
    )
    assert via_qa_paths.matched is True
    assert via_qa_paths.qa_paths == ("web/cart.tsx",)
    assert via_qa_paths.journeys == ()

    via_journey_edit = match_pr_surface(
        [".claude/skills/verify-legacy/features/checkout.md"],
        qa_paths=("web/**",),
        feature_map=legacy_map,
    )
    assert via_journey_edit.matched is True
    assert via_journey_edit.journey_files == ("checkout",)

    no_map = match_pr_surface(
        ["src/billing.py"],
        feature_map=None,
        qa_plan=QaPlan("verify-legacy", SHA, (Journey("checkout"), Journey("Bad_Id")), ()),
    )
    assert no_map.matched is True
    assert no_map.associated_journeys == ("checkout",)
    assert no_map.journeys == ("checkout",)
