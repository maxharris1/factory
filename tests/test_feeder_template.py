"""Feeder intake template (issue #204): criteria, Risk, Plan first, Depends on.

parse_intake is pure. The feeder tests use the fakes from tests/test_feeder.py;
nothing reaches a real tracker.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from lib.factory_md import parse_factory_context
from lib.feeder import parse_intake, plan_mode_for
from lib.feeder.template import IntakeTemplate, _brief, parse_brief_design_refs, ui_surface_warnings
from lib.feeder_gates import LINK_REFERENCES_MAX
from lib.handoff import parse_comment
from lib.journeys import Journey, QaCheck, QaCriterion, QaPlan, skill_dir
from tests.test_feeder import (
    BASE_SHA,
    FACTORY_MD,
    LINEAR_FACTORY_MD,
    LINEAR_ORCH,
    FakeLinear,
    headers,
    issue,
    linear_issue,
    make_feeder,
    rows,
)

HOME = "owner/app"


def body(*, criteria=("- [ ] It works.",), risk="Risk: low", plan="Plan first: no",
         depends="Depends on: none", extra: str = "") -> str:
    parts = [extra, risk, plan, depends]
    if criteria is not None:
        parts += ["", "## Acceptance criteria", "", *criteria]
    return "\n".join(part for part in parts if part is not None) + "\n"


def codes(text: str, labels=()) -> set[str]:
    return {defect.code for defect in parse_intake(text, labels).defects}


def wakes(tmp_path: Path) -> list[sqlite3.Row]:
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(
            "SELECT * FROM jobs WHERE recipient = 'grok' AND action = 'refused'"
        ).fetchall()


def flags(tmp_path: Path) -> set[tuple[str, str, str]]:
    with sqlite3.connect(tmp_path / "orch.db") as connection:
        return set(connection.execute("SELECT repo, ticket_id, reason FROM needs_attention"))


def nothing_written(github) -> bool:
    return not github.branches and not github.pulls and not github.posted and not github.labels


# --- the parser ---------------------------------------------------------------


def test_a_full_template_parses_with_no_defects() -> None:
    parsed = parse_intake(body(criteria=("- [ ] One.", "- [x] Two.", "* Three", "1. Four")), ())
    assert parsed.defects == ()
    assert parsed.criteria == ("One.", "Two.", "Three", "Four")
    assert parsed.risk == "low"
    assert parsed.plan_first is False
    assert parsed.depends_on == "none"


def test_no_criteria_section_or_no_items_is_no_criteria() -> None:
    assert codes(body(criteria=None)) == {"no-criteria"}
    assert codes(body(criteria=())) == {"no-criteria"}
    assert codes(body(criteria=("- [ ]", "- [ ]   "))) == {"no-criteria"}


def test_criteria_stop_at_the_next_heading_of_the_same_level() -> None:
    text = body(criteria=("- [ ] Mine.",)) + "\n## Notes\n\n- not a criterion\n"
    assert parse_intake(text, ()).criteria == ("Mine.",)
    nested = body(criteria=("- [ ] Mine.", "", "### Detail", "", "- also mine"))
    assert parse_intake(nested, ()).criteria == ("Mine.", "also mine")


def test_a_fenced_template_does_not_count() -> None:
    text = "```\n" + body() + "```\n"
    assert codes(text) == {"no-criteria", "no-risk", "no-plan-first", "no-depends-on"}


@pytest.mark.parametrize(
    "criterion",
    [
        "Merges without conflict against every other open PR.",
        "Merges cleanly with the other PRs in the lane.",
        "No conflicts with any open pull request.",
        "PR #157 is merged first.",
        "Pull request #157 is merged first.",
        "Waits for pull requests #3 and #4.",
        "Lands after PR 12.",
        "Lands after https://github.com/owner/app/pull/12 does.",
        "Lands after PR #12; plan at https://github.com/owner/app/pull/12#issuecomment-5.",
    ],
)
def test_an_other_prs_criterion_is_refused(criterion: str) -> None:
    parsed = parse_intake(body(criteria=(f"- [ ] {criterion}",)), ())
    assert {defect.code for defect in parsed.defects} == {"other-prs-criterion"}
    assert criterion in parsed.defects[0].reason
    assert "Blocked by" in parsed.defects[0].reason


@pytest.mark.parametrize(
    "criterion",
    [
        "Follows the plan at https://github.com/owner/app/pull/3925#issuecomment-123.",
        "Follows the [plan](https://github.com/owner/app/pull/3925#issuecomment-123).",
        "Follows the plan at <https://github.com/owner/app/pull/3925#issuecomment-123>.",
        "Follows the plan at https://github.com/owner/app/issues/3978#issuecomment-123.",
    ],
    ids=["bare", "link", "autolink", "issue"],
)
def test_a_comment_permalink_criterion_is_accepted(criterion: str) -> None:
    parsed = parse_intake(body(criteria=(f"- [ ] {criterion}",)), ())
    assert parsed.defects == ()
    assert parsed.criteria == (criterion,)


@pytest.mark.parametrize(
    ("lines", "joined"),
    [
        (("- [ ] No conflicts with", "  any open pull request."), "No conflicts with any open pull request."),
        (("- [ ] No conflicts with", "any open pull request."), "No conflicts with any open pull request."),
        (("1. Lands after", "", "   pull request #12."), "Lands after pull request #12."),
    ],
    ids=["indented", "lazy", "after-blank"],
)
def test_a_wrapped_other_prs_criterion_is_refused(lines: tuple[str, ...], joined: str) -> None:
    parsed = parse_intake(body(criteria=lines), ())
    assert {defect.code for defect in parsed.defects} == {"other-prs-criterion"}
    assert joined in parsed.defects[0].reason


def test_wrapped_items_stay_separate_items() -> None:
    parsed = parse_intake(
        body(criteria=("- [ ] The feeder", "  refuses it.", "", "Notes after the list.",
                       "- [ ] ops: Max restarts", "  the poller.")),
        (),
    )
    assert parsed.criteria == ("The feeder refuses it.",)
    assert parsed.ops_criteria == ("Max restarts the poller.",)


@pytest.mark.parametrize(
    "criterion",
    [
        "Users can manually trigger the retry from the dashboard.",
        "Operators can edit the list by hand.",
        "The dispatcher can restart the stuck job.",
    ],
)
def test_functionality_that_mentions_manual_work_is_a_builder_criterion(criterion: str) -> None:
    parsed = parse_intake(body(criteria=(f"- [ ] {criterion}",)), ())
    assert parsed.defects == ()
    assert parsed.criteria == (criterion,)


@pytest.mark.parametrize(
    "criterion",
    ["Manually rotate the key.", "By hand, clear the stale lock.", "Restart the poller.",
     "Max sets ORCH_LIMIT to 3.", "The operator installs the poller."],
)
def test_an_operator_step_is_an_ops_criterion(criterion: str) -> None:
    parsed = parse_intake(body(criteria=("- [ ] It works.", f"- [ ] {criterion}")), ())
    assert parsed.ops_criteria == (criterion,)


@pytest.mark.parametrize(
    ("criterion", "expected"),
    [
        ("No conflicts with\n  any open pull request.", (0, 1, 0)),
        ("Pull request #157 is merged first.", (0, 1, 0)),
        ("Users can manually trigger the retry from the dashboard.", (1, 0, 1)),
        ("**Pull request** #157 is merged first.", (0, 1, 0)),
        ("PR **#157** is merged first.", (0, 1, 0)),
        ("`PR` #157 is merged first.", (0, 1, 0)),
        ("Lands after <https://github.com/owner/app/pull/157> does.", (0, 1, 0)),
        ("Evaluates `pr*2` correctly when pr is the pressure ratio.", (1, 0, 1)),
        ("Accepts `pr~1` as the parent revision of branch pr.", (1, 0, 1)),
        ("[PR](https://example.com) #157 is merged first.", (0, 1, 0)),
        ("PR [#157](https://example.com) is merged first.", (0, 1, 0)),
    ],
    ids=["wrapped", "spelled-out", "user-manual", "bold-words", "bold-number", "code",
         "autolink", "code-star", "code-tilde", "link-word", "link-number"],
)
def test_the_feeder_classifies_review_repros(tmp_path: Path, criterion: str, expected) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(criteria=("- [ ] " + criterion,)), template=False)]
    report = feeder.feed_once()
    assert (len(report.fed), report.refused, len(github.pulls)) == expected


@pytest.mark.parametrize(
    ("criterion", "definitions"),
    [
        ("[PR][docs] #157 is merged first.", "[docs]: https://example.com"),
        ("PR [#157][docs] is merged first.", "[docs]: https://example.com"),
        ("[PR][] #157 is merged first.", "[PR]: https://example.com"),
        ("[PR] #157 is merged first.", "[pr]: https://example.com"),
        ("Lands after [the fix][fix] does.", "[fix]: https://github.com/owner/app/pull/157"),
        ("Lands after ![diagram][d] does.", "[d]: https://github.com/owner/app/pull/157"),
        ("Lands after <a href=\"https://github.com/owner/app/pull/157\">the fix</a> does.", ""),
    ],
    ids=["full-word", "full-number", "collapsed", "shortcut", "ref-target", "ref-image", "html-anchor"],
)
def test_the_feeder_refuses_other_prs_criteria_that_resolve_through_the_document(
    tmp_path: Path, criterion: str, definitions: str
) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    text = body(criteria=("- [ ] " + criterion,)) + f"\n{definitions}\n"
    github.issues[HOME] = [issue(7, body=text, template=False)]
    report = feeder.feed_once()
    assert (len(report.fed), report.refused, len(github.pulls)) == (0, 1, 0)


def test_a_bracketed_word_without_a_definition_is_not_an_other_prs_criterion() -> None:
    assert codes(body(criteria=("- [ ] Shows [draft] next to #120.",)) + "\n[draft]: https://example.com\n") == set()


def test_a_plain_issue_reference_is_not_an_other_prs_criterion() -> None:
    assert codes(body(criteria=("- [ ] Fixes the crash in #120.",))) == set()


@pytest.mark.parametrize(
    "criterion",
    [
        "<b>PR</b> #157 is merged first.",
        "PR \\#157 is merged first.",
        "~~PR~~ #157 is merged first.",
        "__Pull request__ #157 is merged first.",
        "*PR* #157 is merged first.",
        "[**PR** #157](https://example.com) is merged first.",
        "PR&nbsp;#157 is merged first.",
        "Lands after [the fix](https://github.com/owner/app/pull/9) does.",
        "![PR #157](diagram.png) is merged first.",
        "PR <span>#157</span> is merged first.",
    ],
)
def test_a_formatted_other_prs_criterion_is_refused(criterion: str) -> None:
    parsed = parse_intake(body(criteria=(f"- [ ] {criterion}",)), ())
    assert {defect.code for defect in parsed.defects} == {"other-prs-criterion"}
    assert repr(criterion) in parsed.defects[0].reason
    assert parsed.criteria == (criterion,)


@pytest.mark.parametrize(
    "criterion",
    ["Keeps `pr_157` as one name.", "Fixes **#120**.", "Edits `lib/feeder.py` **only**.",
     "Parses `pr*2` and `pr~1` literally.", "Renders `<b>pr</b>2` as code.",
     "Escapes `pr\\_2` as written."],
)
def test_formatting_alone_does_not_make_an_other_prs_criterion(criterion: str) -> None:
    assert codes(body(criteria=(f"- [ ] {criterion}",))) == set()


def test_the_brief_keeps_a_formatted_criterion_as_written(tmp_path: Path) -> None:
    criterion = "Edits `lib/feeder.py` **only**."
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(criteria=(f"- [ ] {criterion}",)), template=False)]
    feeder.feed_once()
    _, brief = go_and_brief(github)
    assert f"- {criterion}" in brief.split("### Acceptance criteria")[1].split("###")[0]


def test_ops_criteria_are_flagged_apart_and_alone_are_no_criteria() -> None:
    parsed = parse_intake(
        body(criteria=("- [ ] The feeder refuses it.", "- [ ] ops: Max restarts the poller.",
                       "- [ ] Install the poller on the box by hand.")),
        (),
    )
    assert parsed.defects == ()
    assert parsed.criteria == ("The feeder refuses it.",)
    assert parsed.ops_criteria == ("Max restarts the poller.", "Install the poller on the box by hand.")
    assert codes(body(criteria=("- [ ] [ops] Rotate the key manually.",))) == {"no-criteria"}


@pytest.mark.parametrize(
    ("risk", "labels", "expected", "defect"),
    [
        ("Risk: low", (), "low", False),
        ("Risk: High", (), "high", False),
        ("risk: low", ("risk:high",), "high", False),
        ("Risk: high", (), "high", False),
        (None, (), None, True),
        (None, ("risk:high",), "high", True),
        ("Risk: medium", (), None, True),
    ],
)
def test_risk_comes_from_the_template_and_is_never_defaulted_low(
    risk, labels, expected, defect
) -> None:
    parsed = parse_intake(body(risk=risk), labels)
    assert parsed.risk == expected
    assert ("no-risk" in {d.code for d in parsed.defects}) is defect


@pytest.mark.parametrize(
    ("line", "expected"),
    [("Plan first: yes", True), ("Plan first (yes/no): no", False), ("**Plan first:** Yes", True),
     ("Plan first: maybe", None), (None, None)],
)
def test_plan_first_is_required(line, expected) -> None:
    parsed = parse_intake(body(plan=line), ())
    assert parsed.plan_first is expected
    assert ("no-plan-first" in {d.code for d in parsed.defects}) is (expected is None)


def test_depends_on_is_required_and_none_is_a_value() -> None:
    assert codes(body(depends=None)) == {"no-depends-on"}
    assert codes(body(depends="Depends on:")) == {"no-depends-on"}
    assert parse_intake(body(depends="Depends on: #116 landed"), ()).depends_on == "#116 landed"


# --- the feeder: no criteria means not fed, with one wake ---------------------


@pytest.mark.parametrize(
    "criteria",
    [None, (), ("- [ ] ops: Max installs the poller.",)],
    ids=["no-section", "no-items", "only-ops"],
)
def test_no_criteria_is_not_fed_and_wakes_once(tmp_path: Path, criteria) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(criteria=criteria), template=False)]
    for _ in range(3):
        report = feeder.feed_once()
        assert report.fed == ()
        assert report.refused == 1
    assert nothing_written(github)
    row = rows(tmp_path / "orch.db")["7"]
    assert row["state"] == "refused-intake"
    assert "acceptance criteria" in row["waiting_reason"].lower()
    jobs = wakes(tmp_path)
    assert len(jobs) == 1
    detail = json.loads(jobs[0]["detail"])
    assert jobs[0]["ticket_id"] == "7"
    assert detail["project_bot"] == "grok-bot"
    assert detail["defects"] == ["no-criteria"]
    assert detail["link"] == github.issues[HOME][0].url
    assert flags(tmp_path) == {(HOME, "7", "intake-refused")}


def test_a_fixed_ticket_feeds_and_clears_its_flag(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(criteria=None), template=False)]
    feeder.feed_once()
    github.issues[HOME] = [issue(7, body=body(), template=False)]
    report = feeder.feed_once()
    assert len(report.fed) == 1
    assert rows(tmp_path / "orch.db")["7"]["state"] == "fed"
    assert flags(tmp_path) == set()
    assert len(wakes(tmp_path)) == 1


def test_a_refused_ticket_that_loses_its_label_is_forgotten(tmp_path: Path) -> None:
    now = [10_000.0]
    feeder, queue, github, _ = make_feeder(tmp_path, now=now)
    github.issues[HOME] = [issue(7, body=body(criteria=None), template=False)]
    feeder.feed_once()
    github.issues[HOME] = []
    now[0] += 60
    feeder.feed_once()
    assert rows(tmp_path / "orch.db") == {}
    assert flags(tmp_path) == set()


def test_a_new_defect_set_wakes_once_more(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(criteria=None), template=False)]
    feeder.feed_once()
    github.issues[HOME] = [issue(7, body=body(criteria=None, risk=None), template=False)]
    feeder.feed_once()
    feeder.feed_once()
    assert len(wakes(tmp_path)) == 2


def test_a_refused_ticket_takes_no_room(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path, box=1)
    github.issues[HOME] = [
        issue(1, body=body(criteria=None), template=False, created_at=1.0),
        issue(2, body=body(), template=False, created_at=2.0),
    ]
    report = feeder.feed_once()
    assert [ref.ticket_id for ref in report.fed] == ["501"]
    assert rows(tmp_path / "orch.db")["2"]["state"] == "fed"


def test_a_feeding_ticket_is_not_rechecked(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.fail["comment"] = 1
    github.issues[HOME] = [issue(7, body=body(), template=False)]
    feeder.feed_once()
    assert rows(tmp_path / "orch.db")["7"]["state"] == "error"
    github.issues[HOME] = [issue(7, body=body(criteria=None), template=False)]
    report = feeder.feed_once()
    assert len(report.fed) == 1
    assert wakes(tmp_path) == []


def test_linear_no_criteria_wake_does_not_mark_a_later_feed_done(tmp_path: Path) -> None:
    linear = FakeLinear()
    feeder, queue, github, _ = make_feeder(
        tmp_path, orch=LINEAR_ORCH, linear=linear, factory_text=LINEAR_FACTORY_MD
    )
    linear.issues = [replace(linear_issue("AUT-7"), body=body(criteria=None))]
    feeder.feed_once()
    assert len(wakes(tmp_path)) == 1
    linear.issues = [replace(linear_issue("AUT-7"), body=body())]
    report = feeder.feed_once()
    assert len(report.fed) == 1
    feeder.feed_once()
    assert rows(tmp_path / "orch.db")["AUT-7"]["state"] == "fed"


# --- the feeder: an other-PRs criterion is refused -----------------------------


def test_the_n02_criterion_is_refused_with_no_status_read(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    text = body(
        criteria=("- [ ] Merges without conflict against every other open PR.",),
        extra="Blocked by #3",
    )
    github.issues[HOME] = [issue(9, body=text, template=False)]
    report = feeder.feed_once()
    assert report.fed == () and report.refused == 1
    assert github.status_reads == []
    assert nothing_written(github)
    row = rows(tmp_path / "orch.db")["9"]
    assert row["state"] == "refused-intake"
    assert "every other open PR" in row["waiting_reason"]
    assert json.loads(wakes(tmp_path)[0]["detail"])["defects"] == ["other-prs-criterion"]


# --- the feeder: risk comes from the template ----------------------------------


def go_and_brief(github, number: int = 501) -> tuple[dict[str, str], str]:
    comments = github.posted[(HOME, number)]
    return headers(comments)[1], parse_comment(comments[0].body).body


def test_no_risk_line_is_refused_and_never_goes_low(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(risk=None), template=False)]
    feeder.feed_once()
    assert nothing_written(github)
    assert json.loads(wakes(tmp_path)[0]["detail"])["defects"] == ["no-risk"]


def test_risk_high_line_goes_high(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(risk="Risk: high"), template=False)]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    assert go["risk"] == "high"
    assert "- Risk: high (from the ticket's Risk line)" in brief
    assert rows(tmp_path / "orch.db")["7"]["risk"] == "high"


def test_a_risk_high_label_raises_a_low_line(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [
        issue(7, body=body(risk="Risk: low"), labels=("factory:ready", "risk:high"), template=False)
    ]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    assert go["risk"] == "high"
    assert "- Risk: high (from the ticket's risk:high label)" in brief


def test_risk_low_line_goes_low_and_says_where_from(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(), template=False)]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    assert go["risk"] == "low"
    assert "- Risk: low (from the ticket's Risk line)" in brief


def test_linear_risk_comes_from_the_template_too(tmp_path: Path) -> None:
    linear = FakeLinear()
    feeder, queue, github, _ = make_feeder(
        tmp_path, orch=LINEAR_ORCH, linear=linear, factory_text=LINEAR_FACTORY_MD
    )
    linear.issues = [replace(linear_issue("AUT-7"), body=body(risk=None))]
    feeder.feed_once()
    assert linear.posted == {}
    linear.issues = [replace(linear_issue("AUT-7"), body=body(risk="Risk: high"))]
    feeder.feed_once()
    go = headers(linear.posted["uuid-AUT-7"])[1]
    assert go["risk"] == "high"


# --- Plan first, Depends on and the ops step -------------------------------------


def test_plan_first_yes_starts_planning_with_one_file(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [
        issue(7, body=body(plan="Plan first: yes", extra="Change lib/x.py."), template=False)
    ]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    assert go["state"] == "planning"
    assert "Plan first: yes" in brief.split("### Ticket")[0]


def test_missing_plan_first_or_depends_on_is_refused(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [
        issue(7, body=body(plan=None), template=False),
        issue(8, body=body(depends=None), template=False),
    ]
    report = feeder.feed_once()
    assert report.refused == 2 and nothing_written(github)
    defects = {job["ticket_id"]: json.loads(job["detail"])["defects"] for job in wakes(tmp_path)}
    assert defects == {"7": ["no-plan-first"], "8": ["no-depends-on"]}


def test_ops_criteria_get_their_own_brief_section(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [
        issue(7, body=body(criteria=("- [ ] It works.", "- [ ] ops: Max restarts the poller.")),
              template=False)
    ]
    feeder.feed_once()
    _, brief = go_and_brief(github)
    head = brief.split("### Ticket")[0]
    builder = head.split("### Acceptance criteria")[1].split("### Ops step")[0]
    ops = head.split("### Ops step (operator action, not the builder's)")[1]
    assert "It works." in builder and "restarts" not in builder
    assert "Max restarts the poller." in ops



@pytest.mark.parametrize("value", ["feature", "bug-fix", "refactoring", "perf-issue"])
def test_a_known_type_line_parses(value: str) -> None:
    parsed = parse_intake(body(extra=f"Type: {value}"), ())
    assert parsed.defects == ()
    assert parsed.ticket_type == value


def test_no_type_line_is_accepted_with_no_type() -> None:
    parsed = parse_intake(body(), ())
    assert parsed.defects == ()
    assert parsed.ticket_type is None


@pytest.mark.parametrize("value", ["bugfix", "Bug", "fix", ""])
def test_an_unknown_type_is_refused_naming_the_valid_values(value: str) -> None:
    parsed = parse_intake(body(extra=f"Type: {value}"), ())
    (defect,) = parsed.defects
    assert defect.code == "bad-type"
    assert "`feature`, `bug-fix`, `refactoring`, `perf-issue`" in defect.reason


def test_the_brief_carries_the_type_line(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(extra="Type: bug-fix"), template=False)]
    feeder.feed_once()
    _, brief = go_and_brief(github)
    assert "\n- Type: bug-fix\n" in brief


def test_a_brief_with_no_type_line_has_none(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(), template=False)]
    feeder.feed_once()
    _, brief = go_and_brief(github)
    assert "- Type:" not in brief


@pytest.mark.parametrize("example", [
    "Schema example:\n\n    type: object\n    properties:\n      name:\n        type: string\n",
    "- A list item.\n\n      Type: object\n",
    "Config example:\n\n    Risk: high\n    Plan first: yes\n    Depends on: #9\n",
])
def test_an_indented_code_example_is_not_ticket_metadata(example: str) -> None:
    parsed = parse_intake(body(extra=example), ())
    assert parsed.defects == ()
    assert (parsed.ticket_type, parsed.risk, parsed.plan_first, parsed.depends_on) == (None, "low", False, "none")


# --- QA journeys from the feature map (#1029) --------------------------------

QA_FACTORY_MD = FACTORY_MD.replace(
    "feeder:\n",
    "qa:\n  enabled: true\n  runners: [claude-cloud]\n  profile: none\n  verify: verify-app\n"
    "  claude_cloud:\n    environment: qa-env\n  lane:\n    boot: bash boot.sh\n"
    "    base_url: http://127.0.0.1:8080\nfeeder:\n",
)
SKILL = ".claude/skills/verify-app"
MAP = (HOME, f"{SKILL}/features")


def journey_ticket(features: str | None, *criteria: str) -> str:
    return body(
        criteria=criteria or ("- [ ] It works.",),
        extra=f"Features: {features}" if features is not None else "",
    )


def map_feeder(tmp_path: Path, factory_text: str = QA_FACTORY_MD, skill: str = SKILL):
    feeder, queue, github, _ = make_feeder(tmp_path, factory_text=factory_text)
    github.trees[HOME] = (("README.md", f"{skill}/SKILL.md", f"{skill}/features/search.md"), False)
    github.dirs[(HOME, f"{skill}/features")] = ("README.md", "create-note.md", "search.md")
    return feeder, github


def test_the_template_carries_journeys_and_qa_criteria() -> None:
    parsed = parse_intake(journey_ticket(
        "create-note, new:bulk-export",
        "- [ ] qa: A note saves offline.",
        "- [ ] qa(bulk-export): Export writes a zip.",
        "- [ ] The API returns 201.",
    ), ())
    assert parsed.defects == ()
    assert parsed.journeys == (Journey("create-note"), Journey("bulk-export", new=True))
    assert parsed.qa_criteria == (
        QaCriterion("A note saves offline."),
        QaCriterion("Export writes a zip.", ("bulk-export",)),
    )
    assert parsed.criteria == (
        "qa: A note saves offline.", "qa(bulk-export): Export writes a zip.", "The API returns 201.",
    )


def test_a_ticket_without_features_has_no_journeys() -> None:
    parsed = parse_intake(body(), ())
    assert (parsed.journeys, parsed.qa_criteria) == ((), ())


@pytest.mark.parametrize(
    ("features", "criterion", "code"),
    [
        (None, "- [ ] qa: A note saves.", "qa-no-features"),
        ("search", "- [ ] qa(create-note): A note saves.", "features-unbound"),
        ("Search_Page", "- [ ] It works.", "features-unknown"),
    ],
)
def test_journey_defects_the_body_shows(features, criterion, code) -> None:
    assert codes(journey_ticket(features, criterion)) == {code}


@pytest.mark.parametrize("tag", ["qa(search):", "(qa)", "[qa]"])
def test_a_qa_criterion_naming_an_operator_action_stays_a_builder_criterion(tag: str) -> None:
    item = f"{tag} Help displays the command the operator runs to reset the index."
    parsed = parse_intake(journey_ticket("search", f"- [ ] {item}"), ())
    assert parsed.defects == ()
    assert parsed.criteria == (item,) and parsed.ops_criteria == ()
    assert [c.text for c in parsed.qa_criteria] == ["Help displays the command the operator runs to reset the index."]


def test_a_qa_binding_on_an_operator_action_criterion_is_checked() -> None:
    assert codes(journey_ticket(
        "search",
        "- [ ] qa(typo): Help displays the command the operator runs to reset the index.",
        "- [ ] It works.",
    )) == {"features-unbound"}


@pytest.mark.parametrize(
    "skill",
    [".claude/skills/verify-app", ".cursor/skills/verify-app", ".agents/skills/verify-app",
     "apps/web/.cursor/skills/verify-app"],
)
def test_the_map_is_read_where_the_verify_skill_lives_at_the_base(tmp_path: Path, skill: str) -> None:
    feeder, github = map_feeder(tmp_path, skill=skill)
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket("search"))]
    report = feeder.feed_once()
    assert len(report.fed) == 1 and report.refused == 0
    assert github.tree_reads == [(HOME, BASE_SHA, "")]
    assert github.dir_reads == [(HOME, f"{skill}/features", BASE_SHA)]


NESTED = "apps/web/.cursor/skills/verify-app"


def truncated_monorepo(tmp_path: Path):
    feeder, github = map_feeder(tmp_path, skill=NESTED)
    github.trees[HOME] = (("README.md",), True)
    github.dirs[(HOME, "")] = ("README.md", "apps/", "docs/")
    github.trees[(HOME, "apps")] = (("web/package.json",), True)
    github.dirs[(HOME, "apps")] = ("web/",)
    github.trees[(HOME, "apps/web")] = (
        ("package.json", ".cursor/skills/verify-app/SKILL.md", ".cursor/skills/verify-app/features/search.md"),
        False,
    )
    return feeder, github


def test_a_truncated_tree_is_walked_to_a_nested_verify_skill(tmp_path: Path) -> None:
    feeder, github = truncated_monorepo(tmp_path)
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket("search"))]
    report = feeder.feed_once()
    assert len(report.fed) == 1 and report.refused == 0
    assert github.dir_reads[-1] == (HOME, f"{NESTED}/features", BASE_SHA)


def test_a_walked_map_refuses_a_new_id_it_already_has(tmp_path: Path) -> None:
    feeder, github = truncated_monorepo(tmp_path)
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket("new:search"))]
    report = feeder.feed_once()
    assert report.fed == () and report.refused == 1
    assert json.loads(wakes(tmp_path)[0]["detail"])["defects"] == ["features-exists"]


def test_a_truncated_tree_finds_a_skill_folder_too_big_to_read_whole(tmp_path: Path) -> None:
    feeder, github = map_feeder(tmp_path, skill=".cursor/skills/verify-app")
    github.trees[HOME] = (("README.md",), True)
    github.dirs[(HOME, "")] = ("README.md", ".cursor/")
    github.trees[(HOME, ".cursor")] = ((), True)
    github.dirs[(HOME, ".cursor")] = ("skills/",)
    github.trees[(HOME, ".cursor/skills")] = ((), True)
    github.dirs[(HOME, ".cursor/skills")] = ("verify-app/",)
    github.trees[(HOME, ".cursor/skills/verify-app")] = ((), True)
    github.dirs[(HOME, ".cursor/skills/verify-app")] = ("SKILL.md", "features/")
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket("search"))]
    assert len(feeder.feed_once().fed) == 1


def test_a_skill_the_walk_cannot_reach_leaves_the_ticket_eligible(tmp_path: Path) -> None:
    feeder, github = map_feeder(tmp_path, skill=NESTED)
    github.trees[HOME] = (("README.md",), True)
    github.dirs[(HOME, "")] = tuple(f"pkg{n}/" for n in range(500))
    for n in range(500):
        github.trees[(HOME, f"pkg{n}")] = ((), True)
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket("search"))]
    report = feeder.feed_once()
    assert report.fed == () and report.refused == 0 and report.errors == 1
    assert nothing_written(github)
    assert rows(tmp_path / "orch.db")["7"]["state"] == "eligible"
    assert wakes(tmp_path) == [] and flags(tmp_path) == set()


def test_a_verify_skill_missing_at_the_base_is_retried_and_clears_an_earlier_refusal(
    tmp_path: Path,
) -> None:
    feeder, github = map_feeder(tmp_path)
    tree = github.trees[HOME]
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket("search"))]
    github.dirs[MAP] = ("other.md",)
    assert feeder.feed_once().refused == 1
    assert flags(tmp_path) == {(HOME, "7", "intake-refused")}
    github.trees[HOME] = (("README.md",), False)
    reads = len(github.dir_reads)
    report = feeder.feed_once()
    assert (len(report.fed), report.refused, report.errors) == (0, 0, 1)
    assert github.dir_reads[reads:] == []
    assert rows(tmp_path / "orch.db")["7"]["state"] == "eligible"
    assert flags(tmp_path) == set() and len(wakes(tmp_path)) == 1
    github.trees[HOME] = tree
    github.dirs[MAP] = ("search.md",)
    assert len(feeder.feed_once().fed) == 1


OTHER = "z/.cursor/skills/verify-app"


@pytest.mark.parametrize("value", ["search", "new:search"])
@pytest.mark.parametrize("case", ["unresolved", "wrong-map"])
def test_a_truncated_walk_retries_an_unresolved_skill_and_reads_the_earliest_map(
    tmp_path: Path, value: str, case: str
) -> None:
    feeder, github = map_feeder(tmp_path, skill=NESTED)
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket(value))]
    github.trees[HOME] = (("README.md",), True)
    if case == "unresolved":
        github.dirs[(HOME, "")] = ("README.md", "apps/")
        github.trees[(HOME, "apps")] = (("README.md",), False)
    else:
        github.dirs[(HOME, "")] = ("apps/", "z/")
        github.trees[(HOME, "apps")] = (("README.md",), True)
        github.dirs[(HOME, "apps")] = ("web/",)
        github.trees[(HOME, "apps/web")] = ((".cursor/skills/verify-app/SKILL.md",), False)
        github.trees[(HOME, "z")] = ((".cursor/skills/verify-app/SKILL.md",), False)
        github.dirs[(HOME, f"{OTHER}/features")] = ("other.md",)
    report = feeder.feed_once()
    state = rows(tmp_path / "orch.db")["7"]["state"]
    if case == "unresolved":
        assert (len(report.fed), report.refused, report.errors, state) == (0, 0, 1, "eligible")
        assert nothing_written(github)
        assert wakes(tmp_path) == [] and flags(tmp_path) == set()
    else:
        expected = (1, 0) if value == "search" else (0, 1)
        assert (len(report.fed), report.refused) == expected
        assert github.dir_reads[-1] == (HOME, f"{NESTED}/features", BASE_SHA)
        assert (HOME, f"{OTHER}/features", BASE_SHA) not in github.dir_reads


def tree_with_truncation(github, paths: tuple[str, ...], truncated: set[str], order, partial=()):
    folders = {path.rsplit("/", 1)[0] if "/" in path else "" for path in paths}
    folders |= {"/".join(folder.split("/")[:n]) for folder in folders for n in range(len(folder.split("/")))}
    for folder in folders:
        prefix = f"{folder}/" if folder else ""
        inside = [path.removeprefix(prefix) for path in paths if path.startswith(prefix)]
        key = (HOME, folder) if folder else HOME
        if folder in truncated:
            github.trees[key] = (tuple(partial) if not folder else (), True)
            names = {name.split("/", 1)[0] + ("/" if "/" in name else "") for name in inside}
            github.dirs[(HOME, folder)] = tuple(order(names))
        else:
            github.trees[key] = (tuple(inside), False)


@pytest.mark.parametrize(
    ("skills", "partial"),
    [
        ((NESTED, OTHER), ()),
        ((NESTED, OTHER), (f"{OTHER}/SKILL.md",)),
        ((NESTED, "apps-x/.cursor/skills/verify-app"), ()),
        ((NESTED, "apps-x/.cursor/skills/verify-app"), (f"{NESTED}/SKILL.md",)),
    ],
    ids=["z-later", "z-in-partial-tree", "apps-x-first", "apps-x-first-partial"],
)
@pytest.mark.parametrize("order", [sorted, lambda names: sorted(names, reverse=True)], ids=["sorted", "reversed"])
def test_a_truncated_walk_picks_the_skill_the_full_tree_picks(
    tmp_path: Path, skills: tuple[str, str], partial: tuple[str, ...], order
) -> None:
    feeder, github = map_feeder(tmp_path, skill=NESTED)
    paths = ("README.md", *(f"{skill}/SKILL.md" for skill in skills))
    tree_with_truncation(github, paths, {"", "apps"}, order, partial)
    for skill in skills:
        github.dirs[(HOME, f"{skill}/features")] = ("other.md",)
    winner = skill_dir(paths, "verify-app")
    github.dirs[(HOME, f"{winner}/features")] = ("search.md",)
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket("search"))]
    assert len(feeder.feed_once().fed) == 1
    assert [read for read in github.dir_reads if read[1].endswith("/features")] == [
        (HOME, f"{winner}/features", BASE_SHA)
    ]


def test_a_ticket_with_map_ids_is_fed_after_one_map_read_at_the_base(tmp_path: Path) -> None:
    feeder, github = map_feeder(tmp_path)
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket(
        "create-note, search", "- [ ] qa(create-note): A note saves offline."))]
    report = feeder.feed_once()
    assert len(report.fed) == 1
    assert github.dir_reads == [(*MAP, BASE_SHA)]
    assert wakes(tmp_path) == []


def test_a_ticket_that_adds_a_journey_is_fed(tmp_path: Path) -> None:
    feeder, github = map_feeder(tmp_path)
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket(
        "create-note, new:bulk-export", "- [ ] qa(bulk-export): Export writes a zip."))]
    assert len(feeder.feed_once().fed) == 1


@pytest.mark.parametrize(
    ("features", "code", "named"),
    [("create-note, typo", "features-unknown", "typo"), ("new:search", "features-exists", "search")],
)
def test_a_ticket_the_map_contradicts_is_refused(tmp_path: Path, features, code, named) -> None:
    feeder, github = map_feeder(tmp_path)
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket(features))]
    report = feeder.feed_once()
    assert report.fed == () and report.refused == 1
    assert nothing_written(github)
    row = rows(tmp_path / "orch.db")["7"]
    assert row["state"] == "refused-intake"
    assert named in row["waiting_reason"]
    assert json.loads(wakes(tmp_path)[0]["detail"])["defects"] == [code]


def test_features_with_no_verify_skill_is_refused_with_no_read(tmp_path: Path) -> None:
    feeder, github = map_feeder(tmp_path, factory_text=FACTORY_MD)
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket("search"))]
    feeder.feed_once()
    assert github.dir_reads == []
    assert json.loads(wakes(tmp_path)[0]["detail"])["defects"] == ["features-no-verify"]


@pytest.mark.parametrize("read", ["tree_paths", "dir_names"])
def test_a_failed_map_read_leaves_the_ticket_eligible_until_a_read_works(tmp_path: Path, read: str) -> None:
    feeder, github = map_feeder(tmp_path)
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket("search"))]
    github.fail[read] = 1
    report = feeder.feed_once()
    assert report.fed == () and report.refused == 0 and report.errors == 1
    assert nothing_written(github)
    assert rows(tmp_path / "orch.db")["7"]["state"] == "eligible"
    assert wakes(tmp_path) == [] and flags(tmp_path) == set()
    assert len(feeder.feed_once().fed) == 1


def test_a_ticket_without_features_reads_no_map(tmp_path: Path) -> None:
    feeder, github = map_feeder(tmp_path)
    github.issues[HOME] = [issue(7, template=False, body=body())]
    assert len(feeder.feed_once().fed) == 1
    assert github.dir_reads == []


def test_the_map_is_read_once_per_base_in_a_poll(tmp_path: Path) -> None:
    feeder, github = map_feeder(tmp_path)
    github.issues[HOME] = [
        issue(number, template=False, body=journey_ticket("search")) for number in (7, 8)
    ]
    feeder.feed_once()
    assert len(github.dir_reads) == 1




def fed_brief(tmp_path: Path, ticket: str) -> str:
    feeder, github = map_feeder(tmp_path)
    github.issues[HOME] = [issue(7, template=False, body=ticket)]
    assert len(feeder.feed_once().fed) == 1
    return go_and_brief(github)[1]


def test_a_brief_for_a_ticket_with_journeys_carries_the_qa_plan(tmp_path: Path) -> None:
    brief = fed_brief(tmp_path, journey_ticket(
        "search, new:start-free",
        "- [ ] The API returns 201.",
        "- [ ] qa: The button opens the sign-up form.",
    ))
    assert QaPlan.parse(brief) == QaPlan(
        "verify-app",
        BASE_SHA,
        (Journey("search"), Journey("start-free", new=True)),
        (QaCheck("ac-2", ("search", "start-free"), "The button opens the sign-up form."),),
    )
    order = [brief.index(f"\n### {name}\n") for name in ("Acceptance criteria", "QA journeys", "QA criteria", "Ticket")]
    assert order == sorted(order)
    assert "- ac-2 [search, start-free]: The button opens the sign-up form." in brief


@pytest.mark.parametrize(
    "criterion",
    [
        "- [ ] qa(search,\n  create-note): The note is found by its title.",
        "- [ ] qa:\n  The note is found by its title.",
        "- [ ] qa(search): The note is found\nby its title.",
        "- qa(create-note): The note\n  is found by its title.",
    ],
)
def test_a_wrapped_qa_criterion_briefs_the_whole_tag_and_instruction(tmp_path: Path, criterion: str) -> None:
    ticket = journey_ticket("search, create-note", "- [ ] The API returns 201.", criterion)
    (accepted,) = parse_intake(ticket, ()).qa_criteria
    assert accepted.text == "The note is found by its title."
    plan = QaPlan.parse(fed_brief(tmp_path, ticket))
    assert plan is not None
    assert plan.checks == (QaCheck("ac-2", accepted.journeys or ("search", "create-note"), accepted.text),)


def test_journeys_with_no_qa_criteria_brief_the_journeys_only(tmp_path: Path) -> None:
    brief = fed_brief(tmp_path, journey_ticket("search"))
    assert "### QA journeys" in brief and "### QA criteria" not in brief
    assert QaPlan.parse(brief) == QaPlan("verify-app", BASE_SHA, (Journey("search"),), ())



def test_a_pr_moved_to_a_stacked_base_briefs_that_base_tip(tmp_path: Path) -> None:
    feeder, github = map_feeder(tmp_path)
    github.issues[HOME] = [issue(7, template=False, body=journey_ticket("search"))]
    github.branches[(HOME, "factory/issue-7")] = "f" * 40
    github.branches[(HOME, "factory/issue-6")] = "b" * 40
    github.pulls[(HOME, 77)] = {"head": "factory/issue-7", "base": "factory/issue-6",
                                "title": "t", "body": "Fixes #7", "draft": True}
    assert len(feeder.feed_once().fed) == 1
    brief = parse_comment(github.posted[(HOME, 77)][0].body).body
    assert QaPlan.parse(brief) == QaPlan("verify-app", "b" * 40, (Journey("search"),), ())


def test_a_brief_for_a_ticket_without_features_has_no_qa_sections(tmp_path: Path) -> None:
    brief = fed_brief(tmp_path, body())
    assert "### QA" not in brief
    assert QaPlan.parse(brief) is None


def bounded(*, criteria=("- [ ] It works.",), sections: str = "") -> str:
    return body(criteria=criteria) + sections


def test_assumed_environment_and_out_of_scope_sections_parse() -> None:
    text = bounded(sections=(
        "\n## Assumed environment\n\n- Linux box with Docker.\n- Python 3.12.\n"
        "\n## Out of scope\n\nWindows hosts.\n"
    ))
    parsed = parse_intake(text, ())
    assert parsed.defects == ()
    assert parsed.criteria == ("It works.",)
    assert parsed.assumed_environment == ("Linux box with Docker.", "Python 3.12.")
    assert parsed.out_of_scope == ("Windows hosts.",)


def test_the_sections_are_optional() -> None:
    parsed = parse_intake(body(), ())
    assert parsed.defects == ()
    assert parsed.assumed_environment == () and parsed.out_of_scope == ()


def test_a_nested_out_of_scope_section_is_not_a_criterion() -> None:
    text = body(criteria=("- [ ] Mine.", "", "### Out of scope", "", "- Not mine."))
    parsed = parse_intake(text, ())
    assert parsed.criteria == ("Mine.",)
    assert parsed.out_of_scope == ("Not mine.",)


@pytest.mark.parametrize("criterion", [
    "- [ ] Every ticket gets a brief.",
    "- [ ] All retries back off.",
    "- [ ] It never drops a comment.",
    "- [ ] Any repo can opt in.",
    "- [ ] Each poll reads the map once.",
    "- [ ] Users can always undo.",
])
def test_an_unbounded_criterion_with_no_out_of_scope_warns_and_is_not_refused(criterion: str) -> None:
    parsed = parse_intake(body(criteria=(criterion,)), ())
    assert parsed.defects == ()
    (warning,) = parsed.warnings
    assert criterion.split("] ", 1)[1] in warning
    assert "Out of scope" in warning


def test_an_out_of_scope_section_silences_the_warning() -> None:
    text = bounded(criteria=("- [ ] Every ticket gets a brief.",), sections="\n## Out of scope\n\n- Linear.\n")
    assert parse_intake(text, ()).warnings == ()


@pytest.mark.parametrize("criterion", ["- [ ] It works.", "- [ ] The brief shows the overall count."])
def test_a_bounded_criterion_does_not_warn(criterion: str) -> None:
    assert parse_intake(body(criteria=(criterion,)), ()).warnings == ()


def test_an_unbounded_ops_step_does_not_warn() -> None:
    parsed = parse_intake(body(criteria=("- [ ] It works.", "- [ ] ops: Max restarts every poller.")), ())
    assert parsed.warnings == ()


def test_the_brief_shows_the_sections_beside_the_criteria(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    text = bounded(sections="\n## Assumed environment\n\n- Docker.\n\n## Out of scope\n\n- Linear.\n")
    github.issues[HOME] = [issue(7, body=text, template=False)]
    feeder.feed_once()
    _, brief = go_and_brief(github)
    head = brief.split("### Ticket")[0]
    assert head.index("### Acceptance criteria") < head.index("### Assumed environment") < head.index(
        "### Out of scope")
    assert "### Assumed environment\n- Docker." in head
    assert "### Out of scope\n- Linear." in head
    assert "### Intake warnings" not in head


def test_an_unbounded_criterion_is_fed_with_a_brief_warning(tmp_path: Path) -> None:
    feeder, queue, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(criteria=("- [ ] Every ticket gets a brief.",)), template=False)]
    report = feeder.feed_once()
    assert report.refused == 0
    _, brief = go_and_brief(github)
    warnings = brief.split("### Ticket")[0].split("### Intake warnings")[1]
    assert "Every ticket gets a brief." in warnings
    assert "### Assumed environment" not in brief and "### Out of scope" not in brief


# --- Target branch (#1467) ---------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    ["Target branch: feature/x", "- Target branch: feature/x", "**Target branch:** feature/x",
     "TARGET BRANCH: feature/x", "target branch:feature/x"],
)
def test_a_target_branch_line_names_the_base(line: str) -> None:
    template = parse_intake(body(extra=line), ())
    assert template.target_branch == "feature/x"
    assert template.defects == ()


@pytest.mark.parametrize("extra", [None, "Target branch: default", "Target branch: Default"])
def test_no_line_or_default_is_no_target(extra) -> None:
    template = parse_intake(body(extra=extra), ())
    assert template.target_branch is None
    assert template.defects == ()


@pytest.mark.parametrize(
    "value", ["a..b", "-x", "two words", "", "feature/x~1", "x" * 201],
)
def test_a_bad_target_branch_value_is_a_defect(value: str) -> None:
    template = parse_intake(body(extra=f"Target branch: {value}"), ())
    assert {defect.code for defect in template.defects} == {"bad-target-branch"}
    assert template.target_branch is None


@pytest.mark.parametrize("second", ["Target branch: feature/x", "Target branch: feature/y"])
def test_a_second_target_branch_line_is_a_defect(second: str) -> None:
    template = parse_intake(body(extra=f"Target branch: feature/x\n{second}"), ())
    assert {defect.code for defect in template.defects} == {"bad-target-branch"}
    assert template.target_branch is None


def test_the_tickets_own_head_branch_is_a_defect() -> None:
    text = body(extra="Target branch: factory/issue-7")
    assert codes(text) == set()
    template = parse_intake(text, (), head="factory/issue-7")
    assert {defect.code for defect in template.defects} == {"bad-target-branch"}
    assert "factory/issue-7" in template.defects[0].reason
    assert template.target_branch is None


def test_a_fenced_target_branch_is_an_example() -> None:
    template = parse_intake(body(extra="```\nTarget branch: a..b\nTarget branch: feature/x\n```"), ())
    assert template.target_branch is None
    assert template.defects == ()


@pytest.mark.parametrize(
    ("line", "branch"),
    [("Target branch: release_", "release_"), ("Target branch: feature/__x__", "feature/__x__"),
     ("Target branch: **release_**", "release_"), ("Target branch: *release*", "release"),
     ("Target branch: _release_", "release"), ("**Target branch:** release_", "release_"),
     ("**Target branch: release_**", "release_"), ("__Target branch__: release_", "release_")],
)
def test_a_target_branch_keeps_its_punctuation_inside_markdown_emphasis(line: str, branch: str) -> None:
    template = parse_intake(body(extra=line), ())
    assert (template.target_branch, template.defects) == (branch, ())


@pytest.mark.parametrize(
    "value", ["release*", "*release", "rel*ea*se", "**release*", "release\\_", "release.", "x.lock", "a//b"],
)
def test_a_target_branch_markdown_cannot_hide_a_bad_character(value: str) -> None:
    template = parse_intake(body(extra=f"Target branch: {value}"), ())
    assert [defect.code for defect in template.defects] == ["bad-target-branch"]
    assert template.target_branch is None


_AUT_2281 = "max/aut-2281-new-determination-letters-record-their"


@pytest.mark.parametrize(
    ("line", "branch"),
    [(f"Target branch: `{_AUT_2281}`", _AUT_2281), (f"Target branch: ``{_AUT_2281}``", _AUT_2281),
     (f"Target branch: `` {_AUT_2281} ``", _AUT_2281), (f"**Target branch:** `{_AUT_2281}`", _AUT_2281),
     ("Target branch: `dev`", "dev"),
     ("Target branch: max/[AUT-2281](https://linear.app/aut0/issue/AUT-2281/new-determination-letters-record-"
      "their-servicing-provider-and-source)-new-determination-letters-record-their", _AUT_2281),
     ('Target branch: max/<issue id="…" label="AUT-2281" href="…" />-new-determination-letters-record-their',
      _AUT_2281),
     ('Target branch: max/<issue href="https://linear.app/aut0/issue/AUT-2281" label="AUT-2281" />-new-determination-'
      "letters-record-their", _AUT_2281),
     ("Target branch: *max/[AUT-2281](https://linear.app/aut0/issue/AUT-2281)-new-determination-letters-record-their*",
      _AUT_2281)],
)
def test_a_target_branch_survives_linear_rendering(line: str, branch: str) -> None:
    template = parse_intake(body(extra=line), ())
    assert (template.target_branch, template.defects) == (branch, ())


@pytest.mark.parametrize(
    ("ticket", "branch"),
    [("AUT-2288", _AUT_2281), ("AUT-2289", _AUT_2281),
     ("AUT-2478", "max/aut-817-unassigned-email-queue-offers-no-case"),
     ("AUT-2449", "max/aut-2448-qa-lane-scripts-boot-aut0-with-no-docker"),
     ("AUT-2450", "max/aut-2448-qa-lane-scripts-boot-aut0-with-no-docker"),
     ("AUT-2451", "max/aut-2448-qa-lane-scripts-boot-aut0-with-no-docker"),
     ("AUT-2287", "max/aut-2280-the-llm-service-can-write-an-offer-brief-with")],
)
def test_the_aut0_stacked_tickets_target_lines_parse(ticket: str, branch: str) -> None:
    template = parse_intake(body(extra=f"Target branch: `{branch}`"), ())
    assert (template.target_branch, template.defects) == (branch, ()), ticket


def test_a_backticked_default_is_the_project_base() -> None:
    template = parse_intake(body(extra="Target branch: `default`"), ())
    assert (template.target_branch, template.defects) == (None, ())


@pytest.mark.parametrize(
    "value",
    ["`a..b`", "`two words`", "`release*`", "``x`", "```x```", "`*release*`",
     "max/[AUT-1](https://github.com/x/y)-z", "max/[AUT-1](https://linear.app/a/issue/AUT-2)-z",
     "max/[AUT-1](http://linear.app/a/issue/AUT-1)-z", "max/[AUT-1](https://linear.app.evil/a/issue/AUT-1)-z",
     "max/[AUT-1](https://linear.app/a/issue/AUT-1)/", "max/[AUT-1](https://linear.app/a/issue/AUT-1)..z"],
)
def test_a_target_branch_still_bad_after_unwrap_is_a_defect(value: str) -> None:
    template = parse_intake(body(extra=f"Target branch: {value}"), ())
    assert [defect.code for defect in template.defects] == ["bad-target-branch"]
    assert template.target_branch is None


def test_a_refused_mention_is_quoted_as_written() -> None:
    value = "max/[AUT-1](https://github.com/x/y)-z"
    template = parse_intake(body(extra=f"Target branch: {value}"), ())
    assert value in template.defects[0].reason


@pytest.mark.parametrize(
    "example",
    ["````markdown\n```\nTarget branch: release\n````", "```\n~~~\nTarget branch: release\n```",
     "~~~~\n~~~\nTarget branch: release\n~~~~", "> ```\n> Target branch: release\n> ```",
     "- item\n\n  ```\n  Target branch: release\n  ```"],
)
def test_a_target_branch_inside_any_fence_is_an_example(example: str) -> None:
    template = parse_intake(body() + "\n" + example + "\n", ())
    assert (template.target_branch, template.defects) == (None, ())


def test_a_target_branch_after_a_closed_long_fence_still_counts() -> None:
    template = parse_intake(body(extra="````\n```\n````\nTarget branch: release"), ())
    assert (template.target_branch, template.defects) == ("release", ())


@pytest.mark.parametrize(
    ("text", "plan_first", "risk", "expected"),
    [
        ("Touches: lib/a.py", False, "low", "none"),
        ("Touches: lib/a.py\nAlso see docs/a.md and docs/b.md.", False, "low", "none"),
        ("Touches: lib/a.py, lib/b.py", False, "low", "none"),
        ("Touches: lib/a.py, lib/b.py, lib/c.py", False, "low", "light"),
        ("Touches: lib/a.py, lib/b.py, lib/c.py, lib/d.py", False, "low", "light"),
        ("Touches: lib/a.py, lib/b.py, lib/c.py, lib/d.py, lib/e.py", False, "low", "full"),
        ("Touches: lib/a.py\nAlso see docs/a.md, docs/b.md, docs/c.md.", False, "low", "none"),
        ("Touches: lib/a.py", False, "high", "full"),
        ("Touches: lib/a.py, lib/b.py", False, "high", "full"),
        ("Touches: lib/a.py", True, "low", "full"),
        ("Touches: lib/a.py, lib/b.py", True, "low", "full"),
        ("Mentions lib/a.py and lib/b.py in prose only.", False, "low", "none"),
        ("````markdown\n```\n````\n\nTouches: lib/a.py, lib/b.py", False, "low", "none"),
        ("Touches: lib/a.py\n\nOld ticket example:\n\n    Touches: lib/b.py, lib/c.py", False, "low", "none"),
    ],
    ids=[
        "one-touch-low",
        "one-touch-plus-two-prose-files",
        "two-touches-low",
        "three-touches-low",
        "four-touches-low",
        "five-touches-low",
        "one-touch-plus-three-prose-files",
        "one-touch-high-risk",
        "two-touches-high-risk",
        "one-touch-plan-first-yes",
        "two-touches-plan-first-yes",
        "prose-only-two-files",
        "two-touches-after-nested-four-backtick-fence",
        "one-touch-with-indented-code-example",
    ],
)
def test_plan_mode_for_classifies_touches_risk_and_plan_first(
    text: str, plan_first: bool, risk: str, expected: str
) -> None:
    assert plan_mode_for(text, plan_first, risk=risk) == expected


@pytest.mark.parametrize(
    "extra",
    [
        "Touches: lib/a.py",
        "Touches: lib/a.py\nNotes mention docs/one.md and docs/two.md.",
    ],
    ids=["single-touch", "single-touch-with-prose-files"],
)
def test_feeder_starts_one_touch_low_risk_ticket_building_without_plan_mode(
    tmp_path: Path, extra: str
) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(extra=extra), template=False)]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert go["state"] == "building"
    assert github.labels[(HOME, 501)] == ["factory", "orch:state/building"]
    assert "- Plan mode:" not in head
    assert "- Start: building (1 expected write, 1 in production code)" in head


@pytest.mark.parametrize(
    ("touches", "count"),
    [
        ("Touches: lib/a.py, lib/b.py, lib/c.py", 3),
        ("Touches: lib/a.py, lib/b.py, lib/c.py, lib/d.py", 4),
    ],
    ids=["three-touches", "four-touches"],
)
def test_feeder_routes_three_or_four_touches_low_risk_ticket_to_light_plan(
    tmp_path: Path, touches: str, count: int
) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(extra=touches), template=False)]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert go["state"] == "planning"
    assert github.labels[(HOME, 501)] == ["factory", "orch:state/planning"]
    assert "\n- Plan mode: light\n" in head
    assert f"- Start: planning ({count} expected writes, {count} in production code)" in head


def test_feeder_routes_five_touches_low_risk_ticket_to_full_plan(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    text = body(extra="Touches: lib/a.py, lib/b.py, lib/c.py, lib/d.py, lib/e.py")
    github.issues[HOME] = [issue(7, body=text, template=False)]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert go["state"] == "planning"
    assert github.labels[(HOME, 501)] == ["factory", "orch:state/planning"]
    assert "\n- Plan mode: full\n" in head
    assert "- Start: planning (5 expected writes, 5 in production code)" in head


@pytest.mark.parametrize(
    ("risk_line", "issue_labels"),
    [
        ("Risk: high", ("factory:ready",)),
        ("Risk: low", ("factory:ready", "risk:high")),
    ],
    ids=["risk-high-line", "risk-high-label"],
)
@pytest.mark.parametrize(
    "touches",
    ["Touches: lib/a.py", "Touches: lib/a.py, lib/b.py"],
    ids=["one-touch", "two-touches"],
)
def test_feeder_routes_high_risk_tickets_to_full_plan(
    tmp_path: Path, risk_line: str, issue_labels: tuple[str, ...], touches: str
) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [
        issue(7, body=body(risk=risk_line, extra=touches), labels=issue_labels, template=False)
    ]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert go["state"] == "planning"
    assert github.labels[(HOME, 501)] == ["factory", "orch:state/planning"]
    assert "\n- Plan mode: full\n" in head
    assert "- Start: planning (the ticket is high risk, so it starts with a full plan)" in head


def test_feeder_routes_plan_first_yes_to_full_plan(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    text = body(plan="Plan first: yes", extra="Touches: lib/a.py")
    github.issues[HOME] = [issue(7, body=text, template=False)]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert go["state"] == "planning"
    assert github.labels[(HOME, 501)] == ["factory", "orch:state/planning"]
    assert "\n- Plan mode: full\n" in head
    assert "- Start: planning (the ticket says Plan first: yes)" in head


def test_feeder_keeps_main_fix_with_two_or_three_touches_in_building(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    text = body(extra="Touches: lib/a.py, lib/b.py, lib/c.py")
    github.issues[HOME] = [
        issue(7, body=text, labels=("factory:ready", "factory:main-fix"), template=False)
    ]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert go["state"] == "building"
    assert "orch:state/building" in github.labels[(HOME, 501)]
    assert "- Plan mode:" not in head
    assert "- Start: building (it is a main-fix ticket, so it starts building)" in head


@pytest.mark.parametrize(
    "extra",
    [
        "Example of a Markdown code fence:\n\n"
        + "`" * 4
        + "markdown\n"
        + "`" * 3
        + "\n"
        + "`" * 4
        + "\n\nTouches: lib/a.py, lib/b.py, lib/c.py",
        "Example:\n\n~~~~\n~~~\n~~~~\n\nTouches: lib/a.py, lib/b.py, lib/c.py",
    ],
    ids=["four-backtick-nested-fence", "four-tilde-nested-fence"],
)
def test_feeder_counts_real_touches_after_nested_markdown_fences_for_light_plan(
    tmp_path: Path, extra: str
) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(extra=extra), template=False)]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert go["state"] == "planning"
    assert github.labels[(HOME, 501)] == ["factory", "orch:state/planning"]
    assert "\n- Plan mode: light\n" in head


@pytest.mark.parametrize(
    "extra",
    [
        "Touches: lib/a.py\n\nOld ticket example:\n\n    Touches: lib/b.py, lib/c.py",
        "Touches: lib/a.py\n\nOld ticket example:\n\n    Touches: lib/b.py, lib/c.py, lib/d.py",
        "> ```\n> Touches: lib/b.py, lib/c.py\n> ```\n\nTouches: lib/a.py",
    ],
    ids=[
        "indented-code-example-two-paths",
        "indented-code-example-three-paths",
        "blockquote-fence-example",
    ],
)
def test_feeder_ignores_touches_inside_markdown_code_examples(
    tmp_path: Path, extra: str
) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.issues[HOME] = [issue(7, body=body(extra=extra), template=False)]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert go["state"] == "building"
    assert github.labels[(HOME, 501)] == ["factory", "orch:state/building"]
    assert "- Plan mode:" not in head


def test_feeder_ignores_fenced_example_touches_when_choosing_light_over_full_plan(
    tmp_path: Path,
) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    extra = (
        "Touches: lib/a.py, lib/b.py, lib/c.py\n\nOld ticket example:\n\n"
        + "`" * 4
        + "markdown\nTouches: lib/d.py, lib/e.py\n"
        + "`" * 4
    )
    github.issues[HOME] = [issue(7, body=body(extra=extra), template=False)]
    feeder.feed_once()
    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert go["state"] == "planning"
    assert github.labels[(HOME, 501)] == ["factory", "orch:state/planning"]
    assert "\n- Plan mode: light\n" in head


def _dispatch_comments(tmp_path: Path, comments, factory_text: str):
    from lib.factory_md import parse_factory_md
    from tests.test_dispatcher import comment as make_comment, setup as setup_dispatcher, ticket as make_ticket

    config, _ = parse_factory_md(factory_text)
    assert config is not None
    dispatcher, queue = setup_dispatcher(tmp_path / "dispatch")
    converted = [
        make_comment(item.id, item.body, author="grok-login", created_at=index + 1)
        for index, item in enumerate(comments)
    ]
    dispatcher.process(make_ticket(*converted, factory_config=config))
    return queue


def test_feeder_retry_after_go_failure_reconciles_state_and_labels_to_posted_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory_text = (Path(__file__).resolve().parents[1] / "factory.md").read_text(encoding="utf-8")
    feeder, _, github, _ = make_feeder(tmp_path, factory_text=factory_text)
    real_post = github.post_comment

    def fail_go(repo: str, number: int, text: str) -> str:
        if "kind=go " in text:
            raise RuntimeError("transient go failure")
        return real_post(repo, number, text)

    with monkeypatch.context() as mp:
        mp.setattr(github, "post_comment", fail_go)
        github.issues[HOME] = [issue(7, body=body(extra="Touches: lib/a.py"), template=False)]
        first = feeder.feed_once()
        assert first.errors == 1 and first.fed == ()

    github.issues[HOME] = [issue(7, body=body(extra="Touches: lib/a.py, lib/b.py, lib/c.py"), template=False)]
    second = feeder.feed_once()
    assert len(second.fed) == 1 and second.errors == 0

    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert "- Start: building" in head
    assert "- Plan mode:" not in head
    assert go["state"] == "building"
    assert github.labels[(HOME, 501)] == ["factory", "orch:state/building"]

    queue = _dispatch_comments(tmp_path, github.posted[(HOME, 501)], factory_text)
    job = queue.claim("claude")
    assert job is not None and job.request.action == "build"


@pytest.mark.parametrize(
    "updated_touches",
    ["Touches: lib/a.py", "Touches: lib/a.py, lib/b.py, lib/c.py, lib/d.py, lib/e.py"],
    ids=["edited-to-one-path", "edited-to-five-paths"],
)
def test_feeder_retry_after_go_failure_keeps_light_plan_brief_on_issue_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, updated_touches: str
) -> None:
    factory_text = (Path(__file__).resolve().parents[1] / "factory.md").read_text(encoding="utf-8")
    feeder, _, github, _ = make_feeder(tmp_path, factory_text=factory_text)
    real_post = github.post_comment

    def fail_go(repo: str, number: int, text: str) -> str:
        if "kind=go " in text:
            raise RuntimeError("transient go failure")
        return real_post(repo, number, text)

    with monkeypatch.context() as mp:
        mp.setattr(github, "post_comment", fail_go)
        github.issues[HOME] = [
            issue(7, body=body(extra="Touches: lib/a.py, lib/b.py, lib/c.py"), template=False)
        ]
        assert feeder.feed_once().errors == 1

    github.issues[HOME] = [issue(7, body=body(extra=updated_touches), template=False)]
    assert len(feeder.feed_once().fed) == 1

    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert "- Start: planning" in head
    assert "\n- Plan mode: light\n" in head
    assert go["state"] == "planning"
    assert github.labels[(HOME, 501)] == ["factory", "orch:state/planning"]

    queue = _dispatch_comments(tmp_path, github.posted[(HOME, 501)], factory_text)
    job = queue.claim("claude")
    assert job is not None and job.request.action == "plan"
    detail = json.loads(job.request.detail or "{}")
    assert detail["plan_mode"] == "light"
    assert detail["routing"]["plan_effort"] == "medium"


def test_feeder_retry_after_brief_failure_posts_edited_decision_without_stale_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    real_post = github.post_comment

    def fail_brief(repo: str, number: int, text: str) -> str:
        if "kind=brief " in text:
            raise RuntimeError("transient brief failure")
        return real_post(repo, number, text)

    with monkeypatch.context() as mp:
        mp.setattr(github, "post_comment", fail_brief)
        github.issues[HOME] = [issue(7, body=body(extra="Touches: lib/a.py"), template=False)]
        assert feeder.feed_once().errors == 1

    github.issues[HOME] = [issue(7, body=body(extra="Touches: lib/a.py, lib/b.py, lib/c.py"), template=False)]
    assert len(feeder.feed_once().fed) == 1

    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert "- Start: planning" in head
    assert "\n- Plan mode: light\n" in head
    assert go["state"] == "planning"
    assert github.labels[(HOME, 501)] == ["factory", "orch:state/planning"]


def test_feeder_retry_after_labels_failure_keeps_posted_brief_state(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path)
    github.fail["labels"] = 1
    github.issues[HOME] = [issue(7, body=body(extra="Touches: lib/a.py"), template=False)]
    assert feeder.feed_once().errors == 1

    github.issues[HOME] = [issue(7, body=body(extra="Touches: lib/a.py, lib/b.py, lib/c.py"), template=False)]
    assert len(feeder.feed_once().fed) == 1

    go, brief = go_and_brief(github)
    head = brief.split("###", 1)[0]
    assert "- Start: building" in head
    assert "- Plan mode:" not in head
    assert go["state"] == "building"
    assert github.labels[(HOME, 501)] == ["factory", "orch:state/building"]


def test_feeder_linear_retry_after_go_failure_reconciles_state_to_posted_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    linear = FakeLinear()
    feeder, _, _, _ = make_feeder(
        tmp_path, orch=LINEAR_ORCH, linear=linear, factory_text=LINEAR_FACTORY_MD
    )
    real_post = linear.post_linear_comment

    def fail_go(linear_id: str, text: str) -> str:
        if "kind=go " in text:
            raise RuntimeError("transient linear go failure")
        return real_post(linear_id, text)

    with monkeypatch.context() as mp:
        mp.setattr(linear, "post_linear_comment", fail_go)
        linear.issues = [replace(linear_issue("AUT-7"), body=body(extra="Touches: lib/a.py"))]
        assert feeder.feed_once().errors == 1

    linear.issues = [
        replace(linear_issue("AUT-7"), body=body(extra="Touches: lib/a.py, lib/b.py, lib/c.py"))
    ]
    assert len(feeder.feed_once().fed) == 1

    posted = linear.posted["uuid-AUT-7"]
    go = headers(posted)[1]
    brief = parse_comment(posted[0].body).body.split("###", 1)[0]
    assert "- Start: building" in brief
    assert go["state"] == "building"


UI_QA_FACTORY_MD = QA_FACTORY_MD.replace(
    "  verify: verify-app\n",
    "  verify: verify-app\n  paths:\n    - apps/web/\n",
)


def _ui_context(factory_text: str):
    context, findings = parse_factory_context(factory_text)
    assert context is not None and not [f for f in findings if f.level == "error"]
    return context


def _render_ui_brief(
    text: str,
    *,
    factory_text: str = UI_QA_FACTORY_MD,
    touches: tuple[str, ...] = ("apps/web/src/App.tsx", "lib/x.py"),
) -> str:
    template = parse_intake(text, ())
    return parse_comment(
        _brief(
            issue(7, body=text, template=False),
            _ui_context(factory_text),
            number=501,
            branch="factory/issue-7",
            base="main",
            risk="low",
            state="building",
            visible=False,
            template=template,
            touches=touches,
        )
    ).body


def test_ui_surface_warnings_names_matched_paths() -> None:
    warnings = ui_surface_warnings(
        body(),
        {"apps/web/src/App.tsx", "apps/web/src/Nav.tsx", "lib/x.py"},
        ("apps/web/",),
        (),
    )
    assert len(warnings) == 1
    assert "`apps/web/src/App.tsx`" in warnings[0]
    assert "`apps/web/src/Nav.tsx`" in warnings[0]
    assert "lib/x.py" not in warnings[0]


def test_ui_ticket_without_design_or_qa_is_warned_in_the_brief() -> None:
    text = body()
    assert parse_intake(text, ()).defects == ()
    brief = _render_ui_brief(text)
    warnings = brief.split("### Ticket")[0].split("### Intake warnings")[1]
    assert "`apps/web/src/App.tsx`" in warnings
    assert "lib/x.py" not in warnings


def test_feeder_brief_warns_when_ui_ticket_omits_design_and_qa(tmp_path: Path) -> None:
    feeder, _, github, _ = make_feeder(tmp_path, factory_text=UI_QA_FACTORY_MD)
    text = body(extra="Touches: apps/web/src/App.tsx, lib/x.py")
    github.issues[HOME] = [issue(7, body=text, template=False)]
    report = feeder.feed_once()
    assert len(report.fed) == 1 and report.refused == 0
    _, brief = go_and_brief(github)
    warnings = brief.split("### Ticket")[0].split("### Intake warnings")[1]
    assert "`apps/web/src/App.tsx`" in warnings
    assert "lib/x.py" not in warnings


@pytest.mark.parametrize(
    "text",
    [
        body() + "\n## Design\n\nKeep the header compact.\n",
        body() + "\n## Design & UX Specification\n\nKeep the header compact.\n",
        body() + "\n### design spec\n\nKeep the header compact.\n",
        body() + "\n#### Design & UX\n\nKeep the header compact.\n",
        journey_ticket("search", "- [ ] qa: The page renders."),
    ],
    ids=["h2-design", "h2-design-ux-spec", "h3-design-spec", "h4-design-ux", "qa-criterion"],
)
def test_ui_surface_warnings_quiet_with_design_or_qa(text: str) -> None:
    parsed = parse_intake(text, ())
    assert parsed.defects == ()
    assert ui_surface_warnings(text, {"apps/web/src/App.tsx"}, ("apps/web/",), parsed.qa_criteria) == ()
    brief = _render_ui_brief(text, touches=("apps/web/src/App.tsx",))
    assert "### Intake warnings" not in brief.split("### Ticket")[0]


def test_ui_surface_warnings_quiet_without_qa_paths_or_match() -> None:
    text = body()
    assert ui_surface_warnings(text, {"apps/web/src/App.tsx"}, (), ()) == ()
    assert ui_surface_warnings(text, {"lib/x.py"}, ("apps/web/",), ()) == ()
    brief = _render_ui_brief(text, factory_text=FACTORY_MD, touches=("src/App.tsx",))
    assert "### Intake warnings" not in brief.split("### Ticket")[0]


@pytest.mark.parametrize(
    "snippet",
    [
        "\n```markdown\n## Design & UX Specification\n\nExample.\n```\n",
        "\n## Designer notes\n\nNot a design spec heading.\n",
        "\n# Design\n\nLevel 1 heading does not count.\n",
        "\n##### Design\n\nLevel 5 heading does not count.\n",
    ],
    ids=["fenced-design", "designer-notes", "level-1-design", "level-5-design"],
)
def test_ui_surface_warnings_ignores_fenced_and_non_design_headings(snippet: str) -> None:
    warnings = ui_surface_warnings(body() + snippet, {"apps/web/src/App.tsx"}, ("apps/web/",), ())
    assert len(warnings) == 1
    assert "`apps/web/src/App.tsx`" in warnings[0]


@pytest.mark.parametrize(
    "snippet",
    [
        "\n<!--\n## Design\nAdd a design specification if needed.\n-->\n",
        "\n<!-- ## Design -->\n",
        "\n<!--\n## Design\n",
        "\n<!-- a --> <!-- b\n## Design\n-->\n",
        "\n## <!-- Design -->\n",
        "\n> ## Design\n",
        "\n- ## Design\n",
        "\nExample:\n\n    ## Design\n",
        "\n~~~markdown\n## Design\n~~~\n",
        "\n<h2>Design</h2>\n",
        "\nDesign\n======\n",
        "\n## Design<!-- note -->er\n",
        "\n## Design <!-- note --> notes\n",
        "\n## Design <!-- unclosed\n",
        "\n## Design \\<!-- guidance -->\n",
        "\n## ![Design](mockup.png)\n",
        "\n<!-- a --> <!-- b\n## Design\n--> <!-- c\n## Design\n-->\n",
        "\n<!-- a --> <!-- b\n## Design\n--> ## Design\n",
        "\n<!-- a --> <!-- b\n## Design\n--&gt;\n\n## Design\n",
        "\n<div><!-- open\n\n## Design\n-->\n",
        "\n> <!-- unclosed\n> ## Design\n\n## Design\n",
        "\n- <!-- unclosed\n\n## Design\n",
    ],
    ids=[
        "html-comment-block",
        "html-comment-inline-block",
        "unclosed-html-comment",
        "split-html-comment",
        "comment-only-heading",
        "blockquote-heading",
        "list-item-heading",
        "indented-code-heading",
        "tilde-fenced-heading",
        "raw-html-h2",
        "setext-h1",
        "comment-inside-designer",
        "comment-before-extra-words",
        "unclosed-inline-comment",
        "escaped-inline-comment",
        "image-only-heading",
        "split-comment-reopened-same-line",
        "split-comment-close-then-inline-heading",
        "split-comment-entity-not-closing",
        "html-block-unclosed-comment-across-blank",
        "blockquote-unclosed-comment-hides-following",
        "list-unclosed-comment-hides-following",
    ],
)
def test_ui_surface_warnings_ignores_hidden_comment_and_nested_design_headings(snippet: str) -> None:
    warnings = ui_surface_warnings(body() + snippet, {"ui/main.ts"}, ("ui/",), ())
    assert len(warnings) == 1
    assert "`ui/main.ts`" in warnings[0]


@pytest.mark.parametrize(
    "snippet",
    [
        "\n## Design <!-- guidance -->\n\nKeep the layout compact.\n",
        "\n## <!-- guidance --> Design & UX Specification <!-- optional -->\n\nKeep it compact.\n",
        "\n## Design <!-- note --> & UX\n\nKeep it compact.\n",
        "\n## **Design** <!-- guidance -->\n\nKeep it compact.\n",
        "\n## [Design](https://example.org/spec)\n\nSee linked mockup.\n",
        "\n## Design &amp; UX Spec\n\nKeep it compact.\n",
        "\nDesign\n------\n\nKeep it compact.\n",
        "\nDesign <!-- guidance -->\n------\n\nKeep it compact.\n",
        "\n<!--\n## Design\nplaceholder\n-->\n\n## Design\n\nReal spec.\n",
        "\n<!-- a --> <!-- b\n## Design\nText <!-- close -->\n\n## Design\n\nReal spec.\n",
        '\nSee [syntax](https://example.org "<!--").\n\n## Design\n\nReal spec.\n',
        '\n<script>const s = "<!--";</script>\n\n## Design\n\nReal spec.\n',
        '\n<div title="<!--">\n\n## Design\n\n</div>\n',
        "\n<!-- a --> <!-- b\n## Design\n-->\n\n## Design & UX Specification\nReal spec.\n",
        "\n<!-- a --> <!-- b\n## Design\n-->\n## Design & UX Specification\n",
        "\n<!-- a --> <!-- b\n## Design -->\n\n## Design & UX Specification\n",
        "\n<!-- a --> <!-- b\n## Design\n--->\n\n## Design & UX Specification\n",
        "\n<!--> <!-- b\n## Design\n-->\n\n## Design & UX Specification\n",
        "\n<!-- a --> <!-- b\n```markdown\n## Design\n-->\n\n## Design & UX Specification\n",
        "\n<!-- a --> <!-- b\n    -->\n\n## Design & UX Specification\n",
        "\n<!-- a --> <!-- b\n## Design\n--> <!-- c\n## Design\n-->\n\n## Design & UX\n",
        "\n<div><!-- open\n\n## Design\n-->\n\n## Design & UX Specification\n",
        "\n- <!-- open\n\n  ## Design\n  -->\n\n## Design & UX Specification\n",
        "\n> <!-- a --> <!-- b\n> ## Design\n> -->\n\n## Design & UX Specification\n",
        "\n> <!-- a --> <!-- b\n> ## Design\n-->\n\n## Design & UX Specification\n",
        "\n- <!-- a --> <!-- b\n  ## Design\n-->\n\n## Design & UX Specification\n",
        "\nSome text\n<!-- a --> <!-- b\n## Design\n-->\n\n## Design & UX Specification\n",
    ],
    ids=[
        "trailing-inline-comment",
        "surrounding-inline-comments",
        "mid-heading-inline-comment",
        "bold-with-inline-comment",
        "linked-heading",
        "entity-ampersand",
        "setext-h2",
        "setext-h2-with-comment",
        "after-closed-html-comment",
        "after-split-comment-closed-inline",
        "after-link-title-comment-delimiter",
        "after-script-comment-delimiter",
        "after-html-attr-comment-delimiter",
        "after-split-comment-plain-close",
        "after-split-comment-immediate-heading",
        "after-split-comment-closed-on-heading-line",
        "after-split-comment-triple-dash-close",
        "after-short-comment-then-split-close",
        "after-split-comment-with-unclosed-fence",
        "after-split-comment-indented-close",
        "after-split-comment-reopened-then-closed",
        "after-div-comment-across-blank-line",
        "after-list-comment-across-blank-line",
        "after-blockquote-split-comment-closed-inside",
        "after-blockquote-split-comment-closed-outside",
        "after-list-split-comment-closed-outside",
        "after-paragraph-interrupted-split-comment",
    ],
)
def test_ui_surface_warnings_accepts_actual_design_headings_with_comments_and_formatting(
    snippet: str,
) -> None:
    assert ui_surface_warnings(body() + snippet, {"ui/main.ts"}, ("ui/",), ()) == ()


def test_feeder_brief_ui_warning_distinguishes_hidden_comment_from_real_design_heading(
    tmp_path: Path,
) -> None:
    factory_text = QA_FACTORY_MD.replace(
        "  verify: verify-app\n",
        "  verify: verify-app\n  paths:\n    - ui/\n",
    )
    hidden = body(extra="Touches: ui/main.ts\n\n<!--\n## Design\nAdd a design specification if needed.\n-->")
    real = body(extra="Touches: ui/main.ts\n\n## Design <!-- guidance -->\nKeep the layout compact.")
    assert parse_intake(hidden, ()).defects == ()
    assert parse_intake(real, ()).defects == ()

    feeder_hidden, github_hidden = map_feeder(tmp_path / "hidden", factory_text=factory_text)
    github_hidden.issues[HOME] = [issue(7, body=hidden, template=False)]
    assert len(feeder_hidden.feed_once().fed) == 1
    _, brief_hidden = go_and_brief(github_hidden)
    warnings_hidden = brief_hidden.split("### Ticket")[0].split("### Intake warnings")[1]
    assert "ticket touches UI paths" in warnings_hidden
    assert "`ui/main.ts`" in warnings_hidden

    feeder_real, github_real = map_feeder(tmp_path / "real", factory_text=factory_text)
    github_real.issues[HOME] = [issue(8, body=real, template=False)]
    assert len(feeder_real.feed_once().fed) == 1
    _, brief_real = go_and_brief(github_real)
    head_real = brief_real.split("### Ticket")[0]
    assert "### Intake warnings" not in head_real
    assert "ticket touches UI paths" not in head_real


def test_feeder_brief_suppresses_ui_warning_after_split_html_comment_closed_by_plain_delimiter(
    tmp_path: Path,
) -> None:
    factory_text = QA_FACTORY_MD.replace("qa:\n", "qa:\n  paths: [ui/]\n", 1)
    ticket = body(
        extra=(
            "Touches: ui/main.ts\n\n"
            "<!-- a --> <!-- b\n"
            "## Design\n"
            "-->\n\n"
            "## Design & UX Specification\n"
            "Real spec.\n"
        )
    )
    assert parse_intake(ticket, ()).defects == ()
    feeder, github = map_feeder(tmp_path, factory_text=factory_text)
    github.issues[HOME] = [issue(9, body=ticket, template=False)]
    assert len(feeder.feed_once().fed) == 1
    _, brief = go_and_brief(github)
    head = brief.split("### Ticket")[0]
    assert "### Intake warnings" not in head
    assert "ticket touches UI paths" not in head


@pytest.mark.parametrize(
    ("line", "refs"),
    [
        ("Design ref: https://claude.ai/design/abc", ("https://claude.ai/design/abc",)),
        (
            "Design ref: https://claude.ai/design/abc, docs/mock.png",
            ("https://claude.ai/design/abc", "docs/mock.png"),
        ),
        (
            "Design ref: docs/mock.png   https://claude.ai/design/abc",
            ("docs/mock.png", "https://claude.ai/design/abc"),
        ),
        (
            "Design ref: `https://claude.ai/design/abc`, `docs/mock.png`",
            ("https://claude.ai/design/abc", "docs/mock.png"),
        ),
        ("- **Design ref:** docs/mock.png", ("docs/mock.png",)),
        (
            "Design ref: docs/mock.png, https://claude.ai/design/abc, docs/mock.png",
            ("docs/mock.png", "https://claude.ai/design/abc"),
        ),
    ],
)
def test_a_design_ref_line_parses_into_design_refs(line: str, refs: tuple[str, ...]) -> None:
    parsed = parse_intake(body(extra=line), ())
    assert parsed.defects == ()
    assert parsed.design_refs == refs


@pytest.mark.parametrize("extra", ["", "Design ref: none", "Design ref: None"])
def test_no_or_none_design_ref_is_empty(extra: str) -> None:
    parsed = parse_intake(body(extra=extra), ())
    assert parsed.defects == ()
    assert parsed.design_refs == ()


def test_a_fenced_design_ref_is_ignored() -> None:
    parsed = parse_intake(body(extra="```\nDesign ref: https://evil.test/x\n```"), ())
    assert parsed.defects == ()
    assert parsed.design_refs == ()


@pytest.mark.parametrize(
    "ref",
    [
        "http://x.test/a",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "/etc/passwd",
        "../secret.png",
        "docs/../../x.png",
        "data:image/png;base64",
    ],
)
def test_an_unsafe_design_ref_is_refused(ref: str) -> None:
    parsed = parse_intake(body(extra=f"Design ref: https://claude.ai/design/abc {ref}"), ())
    defects = [defect for defect in parsed.defects if defect.code == "bad-design-ref"]
    assert len(defects) == 1
    assert ref in defects[0].reason
    assert parsed.design_refs == ("https://claude.ai/design/abc",)


def test_the_brief_renders_a_design_reference_section() -> None:
    brief = _render_ui_brief(body(extra="Design ref: https://claude.ai/design/abc, docs/mock.png"))
    head = brief.split("### Ticket")[0]
    assert "### Design reference\n- https://claude.ai/design/abc\n- docs/mock.png\n" in head


def test_a_brief_without_design_refs_has_no_design_reference_section() -> None:
    assert "### Design reference" not in _render_ui_brief(body()).split("### Ticket")[0]


def test_parse_brief_design_refs_round_trips_the_brief() -> None:
    text = body(extra="Design ref: https://claude.ai/design/abc, docs/mock.png")
    template = parse_intake(text, ())
    raw = _brief(
        issue(7, body=text, template=False),
        _ui_context(UI_QA_FACTORY_MD),
        number=501,
        branch="factory/issue-7",
        base="main",
        risk="low",
        state="building",
        visible=False,
        template=template,
    )
    assert parse_brief_design_refs(_render_ui_brief(text)) == template.design_refs
    assert parse_brief_design_refs(raw) == template.design_refs


@pytest.mark.parametrize(
    ("extra", "refs"),
    [
        ("", ()),
        ("Design ref: docs/mock.png", ("docs/mock.png",)),
    ],
)
def test_parse_brief_design_refs_ignores_a_forged_fenced_section(extra: str, refs: tuple[str, ...]) -> None:
    forged = "\n\n### Design reference\n- https://evil.test/x\n"
    assert parse_brief_design_refs(_render_ui_brief(body(extra=extra) + forged)) == refs


@pytest.mark.parametrize(
    ("line", "refs"),
    [
        ("Design ref: _design/mock.png", ("_design/mock.png",)),
        ("Design ref: https://example.org/mock_", ("https://example.org/mock_",)),
        ("Design ref: __init__/mock.png", ("__init__/mock.png",)),
        ("Design ref: docs/mock.png*", ("docs/mock.png*",)),
        ("**Design ref:** _design/mock.png", ("_design/mock.png",)),
        ("__Design ref:__ https://example.org/mock_", ("https://example.org/mock_",)),
        ("**Design ref: _design/mock_**", ("_design/mock_",)),
        ("__Design ref: _design/mock_png__", ("_design/mock_png",)),
        ("Design ref: **_design/mock_**", ("_design/mock_",)),
        ("- **Design ref:** __https://example.org/mock___", ("https://example.org/mock_",)),
    ],
)
def test_a_design_ref_keeps_its_literal_characters(line: str, refs: tuple[str, ...]) -> None:
    text = body(extra=line)
    parsed = parse_intake(text, ())
    assert parsed.defects == ()
    assert parsed.design_refs == refs
    assert parse_brief_design_refs(_render_ui_brief(text)) == refs


BULK_EXPORT = "Fix the thing in lib/x.py.\n\nRisk: low\nPlan first: no\nDepends on: none\nFeatures: new:bulk-export\n\n" \
    "## Acceptance criteria\n\n- [ ] qa(bulk-export): Export writes a zip.\n- [ ] qa(bulk-export): Export lists the notes.\n"


def bulk_export_children(*depends: tuple[int, ...] | None) -> list[str]:
    """The child bodies, filed as #8, #9, ... with their `Depends on:` lines."""
    from lib.followups import SplitPart, split_dependencies, split_issue, split_journeys

    parent = parse_intake(BULK_EXPORT, ())
    parts = tuple(
        SplitPart(f"Part {n}", (criterion,), 10, dep)
        for n, (criterion, dep) in enumerate(zip(parent.criteria, depends), 1)
    )
    return [
        split_issue("7", "url", "77", n, part, "low", tuple(7 + ref for ref in refs), journeys)[1]
        for n, (part, refs, journeys) in enumerate(
            zip(parts, split_dependencies(parts), split_journeys(parts, parent.journeys)), 1
        )
    ]


def test_only_the_split_child_that_adds_a_journey_names_it_new() -> None:
    first, second = bulk_export_children(None, None)
    assert "Features: new:bulk-export\n" in first
    assert "Features: bulk-export\n" in second


def test_independent_split_children_each_add_the_journey() -> None:
    first, second = bulk_export_children((), ())
    assert "Features: new:bulk-export\n" in first and "Features: new:bulk-export\n" in second


def test_a_split_child_using_a_journey_its_predecessor_added_is_fed(tmp_path: Path) -> None:
    from lib.feeder_gates import Progress, RefStatus, github_ref

    feeder, github = map_feeder(tmp_path)
    github.dirs[MAP] = (*github.dirs[MAP], "bulk-export.md")
    github.statuses[github_ref(HOME, 8)] = RefStatus(Progress.DONE)
    _, second = bulk_export_children(None, (1,))
    github.issues[HOME] = [issue(8, template=False, body=second)]
    report = feeder.feed_once()
    assert len(report.fed) == 1 and report.refused == 0


def test_a_split_child_waits_on_the_open_predecessor_that_adds_its_journey(tmp_path: Path) -> None:
    from lib.feeder_gates import Progress, RefStatus, github_ref

    feeder, github = map_feeder(tmp_path)
    first, second = bulk_export_children(None, None)
    github.issues[HOME] = [issue(8, template=False, body=first), issue(9, template=False, body=second)]
    github.statuses[github_ref(HOME, 8)] = RefStatus(Progress.OPEN)

    report = feeder.feed_once()

    assert (len(report.fed), report.blocked, report.refused) == (1, 1, 0)
    assert rows(tmp_path / "orch.db")["9"]["waiting_reason"] == "waiting on #8"
    assert wakes(tmp_path) == []
    assert flags(tmp_path) == set()


def test_a_journey_still_missing_once_the_blockers_land_is_refused(tmp_path: Path) -> None:
    from lib.feeder_gates import Progress, RefStatus, github_ref

    feeder, github = map_feeder(tmp_path)
    _, second = bulk_export_children(None, None)
    github.issues[HOME] = [issue(9, template=False, body=second)]
    github.statuses[github_ref(HOME, 8)] = RefStatus(Progress.OPEN)
    assert feeder.feed_once().blocked == 1

    github.statuses[github_ref(HOME, 8)] = RefStatus(Progress.DONE)
    report = feeder.feed_once()

    assert (report.fed, report.refused) == ((), 1)
    row = rows(tmp_path / "orch.db")["9"]
    assert row["state"] == "refused-intake" and "bulk-export" in row["waiting_reason"]


def test_a_ticket_refused_for_a_journey_its_landed_blockers_never_added_waits_on_no_one(
    tmp_path: Path,
) -> None:
    from lib.feeder import feeder_items
    from lib.feeder_gates import Progress, RefStatus, github_ref

    feeder, queue, github, _ = make_feeder(tmp_path, factory_text=QA_FACTORY_MD, box=1)
    github.trees[HOME] = (("README.md", f"{SKILL}/SKILL.md", f"{SKILL}/features/search.md"), False)
    github.dirs[MAP] = ("README.md", "create-note.md", "search.md")
    github.statuses[github_ref(HOME, 8)] = RefStatus(Progress.DONE)
    late = body(
        criteria=("- [ ] qa(bulk-export): Export writes a zip.",),
        extra="Touches: lib/x.py\nFeatures: bulk-export",
        depends="Depends on: #8",
    )
    github.issues[HOME] = [
        issue(1, created_at=1.0, body=body(extra="Touches: docs/y.md"), template=False),
        issue(2, created_at=2.0, body=body(extra="Touches: lib/x.py"), template=False),
        issue(9, created_at=9.0, body=late, template=False),
    ]

    report = feeder.feed_once()

    assert rows(tmp_path / "orch.db")["9"]["state"] == "refused-intake"
    with queue.connect() as connection:
        unblocks = {item["issue"]: item["unblocks"] for item in feeder_items(connection)}
    assert (unblocks["1"], unblocks["2"]) == (0, 0)
    assert [github.pulls[(HOME, int(fed.ticket_id))]["head"] for fed in report.fed] == [
        "factory/issue-1"
    ]


def test_parse_intake_reads_goal_section() -> None:
    text = bounded(sections=(
        "\n## Goal\nA tester can repeat a journey\nusing only disposable data.\n"
        "\n## Out of scope\n\n- Production snapshots.\n"
    ))
    parsed = parse_intake(text, ())
    assert parsed.defects == ()
    assert parsed.goal == ("A tester can repeat a journey using only disposable data.",)
    assert parsed.criteria == ("It works.",)
    assert parsed.out_of_scope == ("Production snapshots.",)
    assert parse_intake(body(), ()).goal == ()


ROUTED_FACTORY_MD = UI_QA_FACTORY_MD.replace("review:\n", "routing:\n  budget: medium\nreview:\n", 1)


def test_a_routed_brief_names_no_worker_as_assigned() -> None:
    text = body(criteria=("- [ ] It works.",), extra="Type: bug-fix")
    brief = _render_ui_brief(text, factory_text=ROUTED_FACTORY_MD)
    head = brief.split("### Ticket")[0]
    assert "Builder:" not in head
    assert "- Workers: the `medium` routing budget picks the builder and reviewer at dispatch" in head
    assert "- Risk: low" in head
    assert "- Type: bug-fix" in head
    assert "- PR: #501 on branch `factory/issue-7` off `main`" in head
    assert "### Acceptance criteria\n- It works." in head


def test_a_fixed_brief_keeps_the_default_pair() -> None:
    head = _render_ui_brief(body()).split("### Ticket")[0]
    assert "\n- Builder: claude; reviewer: codex\n" in head
    assert "- Workers:" not in head


def test_link_definitions_past_the_limit_are_prose() -> None:
    definitions = "\n".join(f"[pr-{number}]: https://github.com/o/r/pull/{number}" for number in range(1, 26))

    def named(number: int) -> set[str]:
        text = f"## Acceptance criteria\n\n- Lands after [it][pr-{number}]\n\n{definitions}\n"
        return codes(text)

    assert "other-prs-criterion" in named(LINK_REFERENCES_MAX)
    assert "other-prs-criterion" not in named(LINK_REFERENCES_MAX + 1)


def test_a_long_run_of_blanks_reads_as_a_short_one() -> None:
    def fields(gap: str) -> IntakeTemplate:
        return parse_intake(
            f"##{gap}Acceptance criteria\n\n- ac-1:{gap}x\n\n{gap[:3]}Risk:{gap}low{gap}\nDepends on: none{gap}\n", ()
        )

    long, short = fields(" " * 2_000), fields(" " * 40)
    assert long == short
    assert (long.risk, long.depends_on) == ("low", "none")


@pytest.mark.parametrize("mark", ["\u2028", "\u2029", "\x0c", "\x0b", "\x1c", "\x85"])
def test_a_character_markdown_does_not_end_a_line_at_keeps_fenced_fields_out(mark: str) -> None:
    fenced = f"One{mark * 3}two\n\n```\nRisk: low\n```\n"
    assert parse_intake(fenced, ()).risk is None
    assert parse_intake(f"{fenced}\nRisk: high\n", ()).risk == "high"


@pytest.mark.parametrize("end", ["\r\n", "\r"])
def test_a_carriage_return_ends_a_line_inside_and_outside_a_fence(end: str) -> None:
    text = "Intro\n\n```\nRisk: low\n```\n\nRisk: high\n".replace("\n", end)
    assert parse_intake(text, ()).risk == "high"
