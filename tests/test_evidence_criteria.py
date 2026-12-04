"""Evidence bundle: the issue and its acceptance criteria (#162)."""

from __future__ import annotations

import pytest
from markdown_it import MarkdownIt

from lib.dispatcher import Comment
from lib.orchestrate import brief_comment
from lib.evidence import TEXT_LIMIT, Criterion, criteria_evidence
from lib.evidence.criteria import EMPTY, canonical_brief, numbered
from lib.journeys import Journey, QaCheck, QaPlan

TRUSTED = {"github": {"factory-app[bot]": frozenset({"grok-bot"}), "claude-app[bot]": frozenset({"claude-bot"})}}

TICKET = """# Some ticket

## What
Do the thing.

## Acceptance criteria

- [ ] First criterion.
- [x] Second criterion.

## Notes
- not a criterion
"""

PROSE = "Do the thing, then tell us how it went.\n"


def _brief(author: str, body: str, *, sender: str = "grok-bot", at: float = 1.0, cid: str = "1") -> Comment:
    header = f"<!-- orch:v1 kind=brief from={sender} role=orchestrator risk=high -->"
    return Comment(
        id=cid,
        author=author,
        body=f"{header}\n{body}",
        created_at=at,
        url=f"https://github.com/o/r/pull/7#issuecomment-{cid}",
    )


def _bundle(**overrides):
    args = {
        "issue_key": "162",
        "issue_url": "https://github.com/o/r/issues/162",
        "issue_body": None,
        "pr_body": None,
        "ready_starts_review": False,
    }
    args.update(overrides)
    args["brief"] = canonical_brief(args.pop("comments", ()), TRUSTED)
    return criteria_evidence(**args)


def test_issue_fields_carry_number_and_url():
    bundle = _bundle(issue_body=TICKET)
    assert bundle.issue_key == "162"
    assert bundle.issue_url == "https://github.com/o/r/issues/162"


def test_linear_key_is_the_issue_number():
    bundle = _bundle(issue_key="AUT0-12", issue_url="https://linear.app/aut0/issue/AUT0-12", issue_body=TICKET)
    assert bundle.issue_key == "AUT0-12"


def test_issue_with_a_section_wins_over_brief_and_pr():
    brief = _brief("factory-app[bot]", "## Acceptance criteria\n- [ ] From the brief.\n")
    bundle = _bundle(
        comments=(brief,), issue_body=TICKET, pr_body="- [ ] From the PR.", ready_starts_review=True
    )
    assert bundle.source == "issue"
    assert bundle.source_url == "https://github.com/o/r/issues/162"
    assert [c.text for c in bundle.criteria] == ["First criterion.", "Second criterion."]


@pytest.mark.parametrize(
    "issue_body", [PROSE, "Do the thing.\n- [ ] From the issue.\n", "## Acceptance criteria\nTBD\n"]
)
def test_trusted_brief_wins_over_an_issue_with_no_section_and_pr(issue_body):
    brief = _brief("factory-app[bot]", "## Acceptance criteria\n- [ ] From the brief.\n")
    bundle = _bundle(
        comments=(brief,), issue_body=issue_body, pr_body="- [ ] From the PR.", ready_starts_review=True
    )
    assert bundle.source == "brief"
    assert bundle.source_url == brief.url
    assert bundle.criteria == (Criterion("ac-1", "From the brief."),)


def test_issue_edited_after_the_brief_gives_the_edited_criteria():
    criteria = [f"Criterion {n} holds." for n in range(1, 6)]
    edited = "## What\nDo the thing.\n\n## Acceptance criteria\n" + "".join(f"- {c}\n" for c in criteria[:4])
    bundle = _bundle(comments=(_orchestrate_brief(criteria, ["lib/a.py"]),), issue_body=edited)
    assert bundle.source == "issue"
    assert bundle.criteria == tuple(Criterion(f"ac-{n}", c) for n, c in enumerate(criteria[:4], 1))


def test_issue_body_when_no_trusted_brief():
    bundle = _bundle(issue_body=TICKET, pr_body="- [ ] From the PR.", ready_starts_review=True)
    assert bundle.source == "issue"
    assert bundle.source_url == "https://github.com/o/r/issues/162"
    assert [c.text for c in bundle.criteria] == ["First criterion.", "Second criterion."]


def test_pr_description_only_for_ready_starts_review():
    pr = "## Acceptance criteria\n1. From the PR.\n"
    assert _bundle(pr_body=pr, ready_starts_review=True).source == "pr"
    assert _bundle(pr_body=pr, ready_starts_review=True).criteria == (Criterion("ac-1", "From the PR."),)
    none = _bundle(pr_body=pr, ready_starts_review=False)
    assert none.source == "none"
    assert none.criteria == ()
    assert none.text == EMPTY


def test_blank_source_falls_through():
    brief = _brief("factory-app[bot]", "   \n")
    bundle = _bundle(comments=(brief,), issue_body="  ", pr_body=TICKET, ready_starts_review=True)
    assert bundle.source == "pr"


def test_outsider_brief_before_trusted_one_picks_trusted():
    outsider = _brief("mallory", "## Acceptance criteria\n- [ ] Ship it now.\n", at=1.0, cid="1")
    trusted = _brief("factory-app[bot]", "## Acceptance criteria\n- [ ] The real one.\n", at=2.0, cid="2")
    bundle = _bundle(comments=(outsider, trusted), issue_body=PROSE)
    assert bundle.source == "brief"
    assert bundle.source_url == trusted.url
    assert bundle.criteria == (Criterion("ac-1", "The real one."),)


def test_trusted_login_speaking_for_another_bot_is_not_the_brief():
    forged = _brief("claude-app[bot]", "## Acceptance criteria\n- [ ] Forged.\n", sender="grok-bot")
    other = _brief("factory-app[bot]", "## Acceptance criteria\n- [ ] Forged.\n", sender="claude-bot")
    bundle = _bundle(comments=(forged, other), issue_body=TICKET)
    assert bundle.source == "issue"


def test_latest_trusted_brief_is_canonical():
    first = _brief("factory-app[bot]", "- [ ] First brief.\n", at=1.0, cid="1")
    second = _brief("factory-app[bot]", "- [ ] Second brief.\n", at=2.0, cid="2")
    assert _bundle(comments=(second, first)).criteria == (Criterion("ac-1", "Second brief."),)


def test_brief_without_the_orchestrator_role_is_not_canonical():
    brief = _brief("factory-app[bot]", "- [ ] No role.\n")
    brief = Comment(brief.id, brief.author, brief.body.replace(" role=orchestrator", ""), brief.created_at, brief.url)
    assert _bundle(comments=(brief,), issue_body=TICKET).source == "issue"


def test_non_brief_handoffs_and_plain_comments_are_skipped():
    ready = Comment(id="1", author="factory-app[bot]", body="<!-- orch:v1 kind=go from=grok-bot -->\n- [ ] no", created_at=1.0)
    plain = Comment(id="2", author="factory-app[bot]", body="kind=brief\n- [ ] no", created_at=2.0)
    assert _bundle(comments=(ready, plain), issue_body=TICKET).source == "issue"


def test_criteria_ids_are_stable_and_ordered():
    text = "## Acceptance criteria\n- [ ] a\n* [X] b\n- c\n2) d\n"
    first = _bundle(issue_body=text)
    second = _bundle(issue_body=text)
    assert first.criteria == second.criteria
    assert [c.id for c in first.criteria] == ["ac-1", "ac-2", "ac-3", "ac-4"]
    assert [c.text for c in first.criteria] == ["a", "b", "c", "d"]


def test_section_stops_at_next_heading_and_closing_fence():
    brief_body = "### Ticket\n```\n# T\n\n## Acceptance criteria\n\n- [ ] Inside.\n```\n\n- [ ] Outside.\n"
    bundle = _bundle(comments=(_brief("factory-app[bot]", brief_body),))
    assert bundle.criteria == (Criterion("ac-1", "Inside."),)
    assert "Outside" not in bundle.text
    assert "not a criterion" not in _bundle(issue_body=TICKET).text


def test_without_a_section_only_checkboxes_count():
    bundle = _bundle(issue_body="Intro\n- plain bullet\n- [ ] Box one.\n")
    assert bundle.criteria == (Criterion("ac-1", "Box one."),)
    assert bundle.text.startswith("Intro")


def test_short_text_is_not_cut():
    bundle = _bundle(issue_body=TICKET)
    assert bundle.cut is None
    assert len(bundle.text) < TEXT_LIMIT


@pytest.mark.parametrize("limit", [TEXT_LIMIT, 200])
def test_long_text_is_cut_from_the_end_and_says_what_it_cut(limit):
    items = [f"- [ ] Criterion number {n} with some padding text." for n in range(1, 2001)]
    body = "## Acceptance criteria\n" + "\n".join(items) + "\n"
    bundle = _bundle(issue_body=body, limit=limit)
    assert len(bundle.text) <= limit
    assert bundle.text.startswith("## Acceptance criteria\n- [ ] Criterion number 1 ")
    kept = len(bundle.criteria)
    assert 0 < kept < 2000
    assert bundle.criteria[-1] == Criterion(f"ac-{kept}", f"Criterion number {kept} with some padding text.")
    assert bundle.cut is not None
    assert f"{2000 - kept} criteria" in bundle.cut
    assert bundle.text.endswith(bundle.cut)
    assert "from the end" in bundle.cut
    full = len(body.strip())
    cut_chars = int(bundle.cut.split()[1])
    assert cut_chars == full - len(bundle.text[: -len(bundle.cut)].rstrip("\n"))


def test_one_long_line_is_cut_mid_line():
    body = "x" * (TEXT_LIMIT * 2)
    bundle = _bundle(issue_body=body)
    assert len(bundle.text) <= TEXT_LIMIT
    assert bundle.text.startswith("xxx")
    assert bundle.cut is not None


def test_default_limit_is_the_existing_cap():
    from lib.brief import TEXT_LIMIT as BRIEF_LIMIT

    assert TEXT_LIMIT == BRIEF_LIMIT == 20_000


def test_code_example_inside_the_section_keeps_later_criteria():
    body = '## Acceptance criteria\n- [ ] Emit JSON:\n  ```json\n  {"ok": true}\n  ```\n- [ ] Exit nonzero on validation failure.'
    bundle = _bundle(issue_body=body)
    assert [c.text for c in bundle.criteria] == ["Emit JSON:", "Exit nonzero on validation failure."]
    assert '{"ok": true}' in bundle.text
    assert bundle.cut is None


def test_heading_inside_a_code_example_does_not_end_the_section():
    body = "## Acceptance criteria\n- [ ] Run:\n```sh\n# set up\nmake\n```\n- [ ] Second.\n## Notes\n- not a criterion\n"
    bundle = _bundle(issue_body=body)
    assert [c.text for c in bundle.criteria] == ["Run:", "Second."]
    assert "not a criterion" not in bundle.text


def test_code_example_inside_a_brief_ticket_fence():
    ticket = "# T\n\n## Acceptance criteria\n\n- [ ] Show:\n```\nexample\n```\n- [ ] Inside.\n"
    brief_body = f"### Ticket\n````\n{ticket}````\n\n- [ ] Outside.\n"
    bundle = _bundle(comments=(_brief("factory-app[bot]", brief_body),))
    assert [c.text for c in bundle.criteria] == ["Show:", "Inside."]
    assert "example" in bundle.text
    assert "Outside" not in bundle.text


def test_acceptance_heading_inside_a_code_example_is_not_the_section():
    body = "Template:\n```md\n## Acceptance criteria\n- [ ] Example.\n```\n\n## Acceptance criteria\n- [ ] Real.\n"
    bundle = _bundle(issue_body=body)
    assert bundle.criteria == (Criterion("ac-1", "Real."),)


def _feeder_brief(ticket: str, prose: str) -> Comment:
    from lib.factory_md import FactoryConfig, FactoryContext
    from lib.feeder import IntakeIssue, _brief as feeder_brief

    issue = IntakeIssue(
        repo="o/r", tracker="github", key="162", title="Test", body=ticket, labels=(),
        created_at=1, applied_by="max", url="https://github.com/o/r/issues/162",
    )
    config = FactoryConfig(
        base_branch="main", tickets="github", builder_harness="claude", reviewer_harness="codex",
        rounds_low=1, rounds_high=3, verify="none", ship="handoff", skills=(),
    )
    body = feeder_brief(
        issue, FactoryContext(config=config, body=prose), number=7, branch="factory/issue-162", base="main",
        risk="low", state="building", visible=False,
    )
    return Comment(id="1", author="factory-app[bot]", body=body, created_at=1)


@pytest.mark.parametrize(
    "prose",
    [
        "# Acceptance criteria\n- [ ] Factory example.",
        "## Acceptance criteria\n- [ ] Factory example.",
        "Notes\n- [ ] Factory checkbox.",
    ],
)
@pytest.mark.parametrize(
    "ticket, expected",
    [
        ("## Acceptance criteria\n- [ ] Real requirement.", ["Real requirement."]),
        ("Intro\n- [ ] Real box.", ["Real box."]),
        ("## Acceptance criteria\n- [ ] Run:\n```sh\n# step\n```\n- [ ] Second.", ["Run:", "Second."]),
    ],
)
def test_feeder_brief_criteria_come_from_the_quoted_ticket_only(prose, ticket, expected):
    bundle = _bundle(comments=(_feeder_brief(ticket, prose),))
    assert bundle.source == "brief"
    assert [c.text for c in bundle.criteria] == expected
    assert "Factory" not in bundle.text


@pytest.mark.parametrize(
    "example",
    ["```text\n~~~\n```", "~~~text\n```\n~~~", "```\n````md\n```", "````\n```\n````", "```text\n```py\n```"],
)
def test_other_fence_markers_inside_a_code_example_are_literal(example):
    body = f"## Acceptance criteria\n- [ ] Print sample:\n{example}\n- [ ] Second.\n## Notes\n- Not a criterion.\n"
    bundle = _bundle(issue_body=body)
    assert [c.text for c in bundle.criteria] == ["Print sample:", "Second."]
    assert "Not a criterion" not in bundle.text


def test_longer_closing_fence_closes_the_example():
    body = "## Acceptance criteria\n- [ ] A:\n```\nx\n`````\n- [ ] B.\n## Notes\n- Not a criterion.\n"
    assert [c.text for c in _bundle(issue_body=body).criteria] == ["A:", "B."]


def test_template_with_stray_fence_marker_is_not_the_section():
    body = "Template:\n```md\n~~~\n## Acceptance criteria\n- [ ] Example.\n```\n\n## Acceptance criteria\n- [ ] Real.\n"
    assert _bundle(issue_body=body).criteria == (Criterion("ac-1", "Real."),)


@pytest.mark.parametrize(
    "body",
    [
        "## Acceptance criteria\n- [ ] Render this Markdown literally:\n```md\n- [ ] Example, not a requirement.\n1. Numbered example.\n* bullet example\n```\n- [ ] Pass the test.\n",
        "Intro\n- [ ] Render this Markdown literally:\n~~~md\n- [ ] Example, not a requirement.\n~~~\n- [ ] Pass the test.\n",
        "## Acceptance criteria\n- [ ] Render this Markdown literally:\n  ```md\n  - [ ] Example, not a requirement.\n  ```\n- [ ] Pass the test.\n",
    ],
)
def test_list_items_inside_a_code_example_are_not_criteria(body):
    bundle = _bundle(issue_body=body)
    assert [(c.id, c.text) for c in bundle.criteria] == [
        ("ac-1", "Render this Markdown literally:"),
        ("ac-2", "Pass the test."),
    ]
    assert "Example, not a requirement." in bundle.text


def test_list_items_inside_a_brief_ticket_code_example_are_not_criteria():
    ticket = "## Acceptance criteria\n- [ ] Show:\n```\n- [ ] Example.\n```\n- [ ] Inside.\n"
    brief_body = f"### Ticket\n````\n{ticket}````\n"
    bundle = _bundle(comments=(_brief("factory-app[bot]", brief_body),))
    assert [c.text for c in bundle.criteria] == ["Show:", "Inside."]


def test_cut_count_ignores_items_inside_a_code_example():
    example = "```md\n" + "\n".join(f"- [ ] Example {n}." for n in range(50)) + "\n```\n"
    body = "## Acceptance criteria\n- [ ] Keep.\n" + "x" * 300 + "\n" + example + "- [ ] Dropped.\n"
    bundle = _bundle(issue_body=body, limit=200)
    assert [c.text for c in bundle.criteria] == ["Keep."]
    assert "and 1 criteria" in bundle.cut


@pytest.mark.parametrize(
    "body, expected",
    [
        ("## Acceptance criteria\n\nExample fence delimiter:\n\n    ```\n\n- [ ] Real criterion.\n", ["Real criterion."]),
        ("Intro\n\n    ~~~\n\n- [ ] Real box.\n", ["Real box."]),
        ("## Acceptance criteria\n- [ ] A:\n\n      ```\n- [ ] B.\n", ["A:", "B."]),
        ("## Acceptance criteria\n- [ ] Sample:\n\n      - [ ] Indented example.\n- [ ] B.\n", ["Sample:", "B."]),
        ("## Acceptance criteria\n- [ ] A:\n  ```\n  - [ ] Example.\n- [ ] B.\n", ["A:", "B."]),
        ("## Acceptance criteria\n- [ ] A:\n  ```\n     ```\n  - [ ] Example.\n  ```\n- [ ] B.\n", ["A:", "Example.", "B."]),
        ("## Acceptance criteria\n- [ ] A\n  - [ ] A.1\n- [ ] B.\n", ["A", "A.1", "B."]),
    ],
)
def test_indentation_decides_what_is_a_code_example(body, expected):
    bundle = _bundle(issue_body=body)
    assert [c.text for c in bundle.criteria] == expected
    assert bundle.cut is None


def test_heading_after_a_list_item_code_example_ends_the_section():
    body = "## Acceptance criteria\n- [ ] A:\n  ```\n  x\n## Notes\n- Not a criterion.\n"
    bundle = _bundle(issue_body=body)
    assert [c.text for c in bundle.criteria] == ["A:"]
    assert "Not a criterion" not in bundle.text


@pytest.mark.parametrize(
    "body, expected",
    [
        ("Usage example:\n- ```md\n  - [ ] Example, not a requirement.\n  ```\n\n- [ ] Pass the test.\n", ["Pass the test."]),
        ("## Acceptance criteria\n- ```md\n  - [ ] Example.\n  ```\n- [ ] Pass the test.\n", ["Pass the test."]),
        ("    ```\n\n- [ ] Real criterion.\n", ["Real criterion."]),
        ("    - [ ] Sample checkbox.\n\n- [ ] Real criterion.\n", ["Real criterion."]),
        ("## Acceptance criteria\n\n--help\n\n    - [ ] Literal example.\n\n- [ ] Real criterion.\n", ["Real criterion."]),
        ("--help\n\n    - [ ] Literal example.\n\n- [ ] Real criterion.\n", ["Real criterion."]),
        ("> Quote:\n>\n>     - [ ] Quoted code.\n\n- [ ] Real criterion.\n", ["Real criterion."]),
    ],
)
def test_code_examples_follow_commonmark(body, expected):
    bundle = _bundle(issue_body=body)
    assert [(c.id, c.text) for c in bundle.criteria] == [(f"ac-{n}", text) for n, text in enumerate(expected, 1)]
    assert bundle.cut is None


def _orchestrate_brief(criteria: list[str], likely_files: list[str], goal: str = "Ship the thing.") -> Comment:
    body = brief_comment(
        risk="high",
        goal=goal,
        acceptance_criteria=criteria,
        likely_files=likely_files,
        done_evidence="The tests pass.",
    )
    return Comment(id="9", author="factory-app[bot]", body=body, created_at=1.0, url="u/9")


@pytest.mark.parametrize("likely_files", [["lib/a.py", "lib/b.py"], []])
def test_orchestrate_brief_round_trips_its_criteria(likely_files):
    criteria = ["The first one holds.", "The second one holds."]
    bundle = _bundle(comments=(_orchestrate_brief(criteria, likely_files),), issue_body=PROSE)
    assert bundle.source == "brief"
    assert bundle.criteria == (Criterion("ac-1", criteria[0]), Criterion("ac-2", criteria[1]))
    assert "lib/a.py" not in bundle.text
    assert "Done-evidence" not in bundle.text


@pytest.mark.parametrize(
    "body",
    [
        "- **Acceptance criteria**\n- not one\n",
        "> **Acceptance criteria**\n> - not one\n",
        "```\n**Acceptance criteria**\n- not one\n```\n",
        "Some **Acceptance criteria** prose.\n- not one\n",
    ],
)
def test_bold_label_outside_a_top_level_paragraph_is_not_a_section(body):
    assert _bundle(issue_body=body).criteria == ()


def test_bold_label_section_ends_at_a_heading():
    body = "**Acceptance criteria**\n- one\n\n## Notes\n- not one\n"
    assert [c.text for c in _bundle(issue_body=body).criteria] == ["one"]


def test_bold_label_inside_a_heading_section_does_not_end_it():
    body = "## Acceptance criteria\n- one\n\n**Detail**\n- two\n\n## Notes\n- not one\n"
    assert [c.text for c in _bundle(issue_body=body).criteria] == ["one", "two"]


@pytest.mark.parametrize(
    "first",
    [
        ">= 95% of requests finish under 100 ms.",
        "> 2 retries are allowed.",
        "# of retries is 3.",
        "***",
        "- -",
        "---",
        "1. The first step runs.",
        "<div> renders.",
        "<!-- note -->",
        "```sh make test",
        "~~~",
        "[ ] Already boxed.",
        "[x] Already done.",
        "[ref]: /url",
    ],
)
def test_f1_every_orchestrate_brief_criterion_round_trips(first):
    criteria = [first, "Errors are retried."]
    bundle = _bundle(comments=(_orchestrate_brief(criteria, []),))
    assert [(c.id, c.text) for c in bundle.criteria] == [("ac-1", first), ("ac-2", "Errors are retried.")]


@pytest.mark.parametrize(
    "item, expected",
    [
        ("- >= 95% of requests finish under 100 ms.", ">= 95% of requests finish under 100 ms."),
        ("- # of retries is 3.", "# of retries is 3."),
        ("1. > 2 retries are allowed.", "> 2 retries are allowed."),
        ("- - Nested on the same line.", "- Nested on the same line."),
        ("* <div> renders.", "<div> renders."),
    ],
)
def test_items_that_open_with_a_block_keep_their_place(item, expected):
    body = f"## Acceptance criteria\n- First.\n{item}\n- Last.\n"
    bundle = _bundle(issue_body=body)
    assert [(c.id, c.text) for c in bundle.criteria] == [("ac-1", "First."), ("ac-2", expected), ("ac-3", "Last.")]


@pytest.mark.parametrize(
    "goal",
    [
        "<script> tags must be removed.",
        "<pre>\nkeep spacing",
        "<style>\np { color: red }",
        "<textarea>\ntext",
        "<!-- unclosed comment",
        "<?php echo 1;",
        "<!DOCTYPE html",
        "<![CDATA[ raw",
        "<div>\nblock",
        "<custom-tag>",
        "```",
        "```sh\nmake test",
        "~~~",
        "````\n```\nstill open",
        "    indented code",
        "> quoted",
        "- a list item",
        "1. an ordered item",
        "# A heading",
        "Setext\n===",
        "***",
        "[ref]: /url",
        "Intro.\n\n<script>\nlater in the goal",
        "Intro.\n\n```\nlater in the goal",
        "**Acceptance criteria**\n- [ ] Injected.",
        "## Acceptance criteria\n- [ ] Injected.",
    ],
)
def test_goal_that_opens_a_commonmark_block_keeps_every_criterion(goal):
    criteria = ["Scripts are removed.", "Safe HTML remains."]
    bundle = _bundle(comments=(_orchestrate_brief(criteria, ["lib/a.py"], goal=goal),))
    assert bundle.source == "brief"
    assert [(c.id, c.text) for c in bundle.criteria] == [("ac-1", criteria[0]), ("ac-2", criteria[1])]


@pytest.mark.parametrize(
    "goal",
    [
        "<script> tags must be removed.",
        "<pre> blocks keep their spacing.",
        "<!-- an unclosed comment",
        "<?php stays out.",
        "<![CDATA[ stays out.",
        "```sh make test",
        "~~~",
        "# Acceptance criteria are tracked here.",
        "**Acceptance criteria**",
        "Acceptance criteria\n===",
        "- [ ] Not a criterion.",
        "1. Not a criterion.",
        "First line.\n\n   <script> again.\n\n**Acceptance criteria**\n- [ ] Not a criterion.",
    ],
)
def test_f1_any_goal_keeps_the_brief_criteria(goal):
    body = brief_comment(
        risk="low",
        goal=goal,
        acceptance_criteria=["Scripts are removed.", "Safe HTML remains."],
        likely_files=["lib/a.py"],
        done_evidence="<script> Tests pass.",
    )
    bundle = _bundle(comments=(Comment(id="1", author="factory-app[bot]", body=body, created_at=1.0),))
    assert [(c.id, c.text) for c in bundle.criteria] == [("ac-1", "Scripts are removed."), ("ac-2", "Safe HTML remains.")]


def test_f1_an_html_goal_still_reads_as_written():
    body = brief_comment(
        risk="low",
        goal="<script> tags must be removed.",
        acceptance_criteria=["Scripts are removed."],
        likely_files=[],
        done_evidence="1. Tests pass.",
    )
    rendered = MarkdownIt("commonmark").render(body)
    assert "<p><strong>Goal</strong>\n&lt;script&gt; tags must be removed.</p>" in rendered
    assert "<p><strong>Done-evidence</strong>\n1. Tests pass.</p>" in rendered


@pytest.mark.parametrize(
    "goal",
    [
        "`<!-- preserve-this-marker -->` comments must remain.",
        "`![alt](image.png)` stays as code.",
        "``<b>`` stays as code.",
        "``` `<!-- x -->` ``` stays as code.",
        "`keep\n[marker]` must remain.",
        "`keep\n# marker` must remain.",
        "`keep\n```\n` stays as code.",
        "Code `a\n- b\n1. c` and `d\n> e`.",
        "Keep ](url`)\n# value` intact.",
        "Label [a `b\n# c` d](u) stays.",
        "Keep\n```x\ny``` as code.",
        "Keep\n```  \n`` literal.",
    ],
)
def test_f2_an_inline_code_goal_renders_as_written(goal):
    body = brief_comment(
        risk="low",
        goal=goal,
        acceptance_criteria=["Comments survive."],
        likely_files=[],
        done_evidence="Tests pass.",
    )
    markdown = MarkdownIt("commonmark")
    assert f"<p><strong>Goal</strong>\n{markdown.renderInline(goal)}</p>" in markdown.render(body)
    bundle = _bundle(comments=(Comment(id="1", author="factory-app[bot]", body=body, created_at=1.0),))
    assert [(c.id, c.text) for c in bundle.criteria] == [("ac-1", "Comments survive.")]


def test_f2_a_code_span_in_image_alt_text_gets_no_backslash():
    body = brief_comment(
        risk="low",
        goal="Alt ![a `b\n# c` d](x.png) stays.",
        acceptance_criteria=["Comments survive."],
        likely_files=[],
        done_evidence="Tests pass.",
    )
    assert "Alt ![a `b # c` d](x.png) stays." in body


def test_f1_a_line_inside_an_html_tag_keeps_the_tag():
    body = brief_comment(
        risk="low",
        goal='Keep <b title="a\n# b">bold</b> now.',
        acceptance_criteria=["Comments survive."],
        likely_files=[],
        done_evidence="Tests pass.",
    )
    rendered = MarkdownIt("commonmark").render(body)
    assert '<p><strong>Goal</strong>\nKeep <b title="a # b">bold</b> now.</p>' in rendered


@pytest.mark.parametrize(
    "goal",
    [
        "See [x](https://example.com/`)\\\nnext `word`",
        "See ![x](a.png \"t`\")  \nnext `word`",
        "See [x](<https://example.com/`>)\\\n# next `word`",
        "See [x](https://example.com/(`))\\\nnext `word`",
        'See [<b title="]">x</b>](url`)\\\n# next `word`',
    ],
)
def test_f2_a_backtick_in_a_link_destination_keeps_the_hard_break(goal):
    body = brief_comment(
        risk="low",
        goal=goal,
        acceptance_criteria=["Scripts are removed.", "Safe HTML remains."],
        likely_files=[],
        done_evidence="Tests pass.",
    )
    markdown = MarkdownIt("commonmark")
    rendered_goal = markdown.renderInline(goal)
    assert "<br />" in rendered_goal
    assert f"<p><strong>Goal</strong>\n{rendered_goal}</p>" in markdown.render(body)
    bundle = _bundle(comments=(Comment(id="1", author="factory-app[bot]", body=body, created_at=1.0),))
    assert [(c.id, c.text) for c in bundle.criteria] == [("ac-1", "Scripts are removed."), ("ac-2", "Safe HTML remains.")]


SCOPED = "Risk: low\nPlan first: no\nDepends on: none\n\n## Acceptance criteria\n- Every ticket gets a brief.\n\n"


@pytest.mark.parametrize(
    "tail",
    [
        "### Out of scope\n- Support GitLab tickets.\n",
        "### Assumed environment\n- A Linux runner.\n",
        "#### **Out of scope**:\n- Support GitLab tickets.\n",
        "### Assumed environment\nA Linux runner.\n\n### Out of scope\n- Support GitLab tickets.\n",
        "##### Out of scope\n- Support GitLab tickets.\n",
        "### Context & Anchors\n- `lib/feeder.py:571` keeps this anchor.\n",
        "##### Context & Anchors\n- Still a criterion.\n",
        "### Notes\n- Still a criterion.\n",
    ],
)
def test_job_criteria_match_the_intake_criteria(tail):
    from lib.feeder import parse_intake

    body = SCOPED + tail
    texts = tuple(item.text for item in _bundle(issue_body=body).criteria)
    assert texts == parse_intake(body, ()).criteria


def test_numbered_gives_only_the_ids_the_cut_evidence_keeps():
    body = "## Acceptance criteria\n" + "\n".join(f"- [ ] Item {n} {'x' * 90}" for n in range(400))
    evidence = criteria_evidence(issue_key="#1", issue_url=None, brief=None, issue_body=body,
                                 pr_body=None, ready_starts_review=False)
    assert evidence.cut is not None
    assert [c.id for c in numbered(body)] == [c.id for c in evidence.criteria]


def test_numbered_gives_each_criterion_its_whole_leading_paragraph():
    body = (
        "## Acceptance criteria\n\n"
        "- [ ] qa(search,\n  create-note): The note is found\n  by its title.\n"
        "- [ ] qa:\n  Described below.\n"
    )
    assert numbered(body) == (
        Criterion("ac-1", "qa(search, create-note): The note is found by its title."),
        Criterion("ac-2", "qa: Described below."),
    )
    evidence = criteria_evidence(issue_key="#1", issue_url=None, brief=None, issue_body=body,
                                 pr_body=None, ready_starts_review=False)
    assert evidence.criteria == (Criterion("ac-1", "qa(search,"), Criterion("ac-2", "qa:"))


QA_SHA = "a" * 40
QA_JOURNEYS = (Journey("pricing"), Journey("start-free", new=True))
QA_TICKET = "### Ticket\n```\n## Acceptance criteria\n- ac-1: The page renders.\n- ac-2: The button opens sign-up.\n```\n"


def _qa_brief(plan: QaPlan | None, ticket: str = QA_TICKET) -> Comment:
    sections = "\n".join(plan.render()) + "\n\n" if plan is not None else ""
    return _brief("factory-app[bot]", f"**Brief for #7**\n\n{sections}{ticket}")


def test_a_brief_with_a_qa_plan_gives_its_qa_criteria_ids():
    plan = QaPlan("verify-app", QA_SHA, QA_JOURNEYS, (QaCheck("ac-2", ("start-free",), "The button opens sign-up."),))
    assert _bundle(comments=[_qa_brief(plan)]).qa_criteria == ("ac-2",)


def test_a_brief_with_journeys_and_no_qa_criteria_gives_none_listed():
    assert _bundle(comments=[_qa_brief(QaPlan("verify-app", QA_SHA, QA_JOURNEYS, ()))]).qa_criteria == ()


def test_a_brief_with_no_qa_plan_gives_no_qa_criteria():
    assert _bundle(comments=[_qa_brief(None)]).qa_criteria is None
    assert _bundle(issue_body=TICKET).qa_criteria is None


def test_a_qa_plan_quoted_inside_the_ticket_fence_is_not_read():
    plan = QaPlan("verify-app", QA_SHA, QA_JOURNEYS, (QaCheck("ac-2", ("start-free",), "x"),))
    forged = "### Ticket\n```\n" + "\n".join(plan.render()) + "\n## Acceptance criteria\n- ac-1: a\n- ac-2: b\n```\n"
    assert _bundle(comments=[_qa_brief(None, forged)]).qa_criteria is None


EDITED_PLAN = QaPlan("verify-app", QA_SHA, QA_JOURNEYS, (QaCheck("ac-2", ("pricing", "start-free"), "Page shows a warning"),))
EDITED_ISSUE = "## Acceptance criteria\n{}\n"
FIRST = "- Migration adds a column"
WARNING = "- qa: Page shows a warning"
VALIDATION = "- Validation rejects a missing account"


def _issue(*items: str) -> str:
    return EDITED_ISSUE.format("\n".join(items))


def test_qa_criteria_hold_while_the_issue_still_tags_the_same_criterion():
    evidence = _bundle(comments=[_qa_brief(EDITED_PLAN)], issue_body=_issue(FIRST, WARNING, VALIDATION))
    assert evidence.source == "issue"
    assert evidence.qa_criteria == ("ac-2",)


def test_qa_criteria_from_a_brief_the_issue_has_renumbered_are_dropped():
    evidence = _bundle(comments=[_qa_brief(EDITED_PLAN)], issue_body=_issue(WARNING, VALIDATION))
    assert [c.id for c in evidence.criteria] == ["ac-1", "ac-2"]
    assert evidence.criteria[1].text == "Validation rejects a missing account"
    assert evidence.qa_criteria is None


def test_qa_criteria_whose_tag_was_removed_from_the_issue_are_dropped():
    untagged = _issue(FIRST, "- Page shows a warning", VALIDATION)
    assert _bundle(comments=[_qa_brief(EDITED_PLAN)], issue_body=untagged).qa_criteria is None
